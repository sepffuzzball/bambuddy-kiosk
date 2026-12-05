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
//
// attachGlobalDragPan() does the same for a whole document: each qualifying
// press pans the nearest ancestor that actually scrolls (overflow-y auto/scroll
// with content taller than its box), so sheets and lists created later need no
// wiring of their own.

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

/** True when `node` is a vertical scroll container with something to scroll. */
export function isScrollableY(node, getStyle) {
  if (!node || node.nodeType !== 1 || typeof getStyle !== 'function') return false;
  let style;
  try { style = getStyle(node); } catch { return false; }
  const oy = style && (style.overflowY || (typeof style.getPropertyValue === 'function' ? style.getPropertyValue('overflow-y') : ''));
  if (oy !== 'auto' && oy !== 'scroll') return false;
  return (node.scrollHeight || 0) > (node.clientHeight || 0) + 1;
}

/** Nearest ancestor of `target` (inclusive) that can scroll vertically, stopping at `root`. */
export function findScrollableAncestor(target, root, getStyle) {
  let node = target;
  while (node && node.nodeType !== 9) {
    if (isScrollableY(node, getStyle)) return node;
    if (node === root) break;
    node = node.parentNode;
  }
  return null;
}

function defaultStyleGetter(doc) {
  const win = doc && doc.defaultView;
  if (win && typeof win.getComputedStyle === 'function') return (el) => win.getComputedStyle(el);
  if (typeof getComputedStyle === 'function') return (el) => getComputedStyle(el);
  return null;
}

/**
 * Shared pan state machine. The scroll element is chosen per press by
 * `resolve(event)` (fixed for attachDragPan, nearest scroller for the global
 * variant); everything after the press is identical.
 */
function createPanner(opts, doc) {
  const now = opts.now || defaultNow;
  const raf = opts.raf || (typeof requestAnimationFrame === 'function' ? requestAnimationFrame : null);
  const caf = opts.caf || (typeof cancelAnimationFrame === 'function' ? cancelAnimationFrame : () => {});
  const setT = opts.setTimeout || setTimeout;
  const clearT = opts.clearTimeout || clearTimeout;

  let press = null; // { el, id, startY, startTop, dragging, samples }
  let fling = null; // { el, id, v, t }
  let suppressTimer = null;
  let suppressArmed = false;

  function setClass(el, on) {
    if (el && el.classList) el.classList[on ? 'add' : 'remove'](opts.className);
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

  function releaseCapture(el, id) {
    try {
      if (typeof el.hasPointerCapture === 'function' && el.hasPointerCapture(id)) {
        el.releasePointerCapture(id);
      }
    } catch { /* pointer already gone */ }
  }

  function endPress() {
    if (!press) return;
    const { el, id, dragging } = press;
    press = null;
    if (dragging) {
      setClass(el, false);
      releaseCapture(el, id);
    }
  }

  function clearSelection() {
    const win = doc && doc.defaultView;
    const sel = win && typeof win.getSelection === 'function' ? win.getSelection() : null;
    if (sel && typeof sel.removeAllRanges === 'function' && !sel.isCollapsed) sel.removeAllRanges();
  }

  function scrollTo(el, top) {
    const max = Math.max(0, (el.scrollHeight || 0) - (el.clientHeight || 0));
    const clamped = Math.min(max, Math.max(0, top));
    el.scrollTop = clamped;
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

  function startFling(el, v) {
    if (!opts.momentum || !raf || Math.abs(v) < opts.minFlingVelocity) return;
    fling = { el, id: null, v, t: now() };
    const step = () => {
      if (!fling) return;
      const t = now();
      const dt = Math.max(1, Math.min(64, t - fling.t));
      fling.t = t;
      const before = el.scrollTop;
      const after = scrollTo(el, before + fling.v * dt);
      fling.v *= Math.pow(opts.friction, dt / 16);
      if (Math.abs(fling.v) < opts.stopVelocity || after === before) {
        fling = null;
        return;
      }
      fling.id = raf(step);
    };
    fling.id = raf(step);
  }

  /** Every pointerdown first stops a fling, disarms suppression and drops a stale press. */
  function reset() {
    stopFling();
    disarmClick();
    if (press) endPress();
  }

  function qualifies(e) {
    if (opts.trustedOnly && e.isTrusted === false) return false;
    if (e.pointerType !== 'mouse') return false; // touch/pen keep native behaviour
    if (e.button !== 0) return false;
    if (e.ctrlKey || e.shiftKey || e.altKey || e.metaKey) return false;
    return true;
  }

  function begin(el, e) {
    if (isPanExcluded(e.target, el)) return;
    if (isOnScrollbar(el, e.clientX, e.clientY)) return;
    press = {
      el,
      id: e.pointerId,
      startY: e.clientY,
      startTop: el.scrollTop,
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
    const el = press.el;
    const dy = e.clientY - press.startY;
    if (!press.dragging) {
      if (Math.abs(dy) < opts.threshold) return;
      press.dragging = true;
      setClass(el, true);
      clearSelection();
      try {
        if (typeof el.setPointerCapture === 'function') el.setPointerCapture(press.id);
      } catch { /* pointer no longer active */ }
    }
    if (e.cancelable !== false && typeof e.preventDefault === 'function') e.preventDefault();
    scrollTo(el, press.startTop - dy);
    const t = now();
    press.samples.push({ y: e.clientY, t });
    if (press.samples.length > 20) press.samples.splice(0, press.samples.length - 20);
  }

  function onPointerUp(e) {
    if (!press || e.pointerId !== press.id) return;
    const { el, dragging: wasDragging, samples } = press;
    const t = now();
    if (wasDragging) samples.push({ y: e.clientY, t });
    endPress();
    if (wasDragging) {
      armClick();
      startFling(el, releaseVelocity(samples, t));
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

  function teardown() {
    const el = press && press.el;
    stopFling();
    disarmClick();
    endPress();
    return el;
  }

  return {
    reset, qualifies, begin, onPointerMove, onPointerUp, onPointerCancel, onLostCapture,
    onClick, onSelectStart, onDragStart, onUserScroll, teardown, setClass,
  };
}

function bind(listeners) {
  for (const [t, type, fn, o] of listeners) t.addEventListener(type, fn, o);
  return () => {
    for (const [t, type, fn, o] of listeners) {
      t.removeEventListener(type, fn, typeof o === 'object' ? false : o);
    }
  };
}

function panListeners(host, clickTarget, p, onPointerDown) {
  return [
    [host, 'pointerdown', onPointerDown, false],
    [host, 'pointermove', p.onPointerMove, false],
    [host, 'pointerup', p.onPointerUp, false],
    [host, 'pointercancel', p.onPointerCancel, false],
    [host, 'lostpointercapture', p.onLostCapture, false],
    [host, 'selectstart', p.onSelectStart, false],
    [host, 'dragstart', p.onDragStart, false],
    [host, 'wheel', p.onUserScroll, { passive: true }],
    [host, 'touchstart', p.onUserScroll, { passive: true }],
    [host, 'keydown', p.onUserScroll, false],
    [clickTarget, 'click', p.onClick, true],
  ];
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
  const doc = opts.doc || element.ownerDocument || null;
  const p = createPanner(opts, doc);
  const unbind = bind(panListeners(element, doc || element, p, (e) => {
    p.reset();
    if (!p.qualifies(e)) return;
    p.begin(element, e);
  }));
  return function teardown() {
    unbind();
    p.teardown();
    p.setClass(element, false);
  };
}

/**
 * Enable mouse drag-panning for every vertical scroll container under `root`.
 * Each qualifying press pans the nearest ancestor of its target whose computed
 * overflow-y is auto/scroll and whose content overflows; with none, the press
 * is left alone. Same threshold, capture, momentum and click rules as
 * attachDragPan. Extra test hook: getComputedStyle(el).
 * @param {Document|HTMLElement} [root]
 * @returns {() => void} teardown
 */
export function attachGlobalDragPan(root = document, options = {}) {
  const opts = { ...DEFAULTS, ...options };
  const doc = opts.doc || (root && root.nodeType === 9 ? root : root.ownerDocument) || null;
  const getStyle = opts.getComputedStyle || defaultStyleGetter(doc);
  const p = createPanner(opts, doc);
  const unbind = bind(panListeners(root, doc || root, p, (e) => {
    p.reset();
    if (!p.qualifies(e)) return;
    const el = findScrollableAncestor(e.target, root, getStyle);
    if (el) p.begin(el, e);
  }));
  return function teardown() {
    unbind();
    const el = p.teardown();
    if (el) p.setClass(el, false);
  };
}
