// Print Workshop kiosk - vanilla JS, no dependencies.
// All dynamic text goes through textContent / attributes; no innerHTML.

import { attachScanner, routeScan, isEditable } from './scan.js';
import { attachGlobalDragPan, DEFAULTS as PAN_DEFAULTS } from './pan.js';
import { SORT_KEYS, loadSort, saveSort, nextSort, sortSpools, spoolNumber } from './invsort.js';
import {
  planUnits, targetableSlots, unitMatches, unitIdFor, displayPosition, cellChoices, choicesFor, slotLabel as unitSlotLabel,
} from './rack.js';
import { THEMES, applyTheme, currentTheme } from './themes.js';
import {
  BRAND_MAX, OTHER_BRAND, brandOptions, matchBrand, validBrand, loadLastBrand, saveLastBrand, paletteColorName,
} from './brand.js';
import {
  SYSTEM_ACTIONS, HEALTH_INTERVAL_MS, confirmGate, healthWatch,
} from './system.js';
import { TICK_MS as DISPLAY_TICK_MS, createDisplayController, idleMsFrom } from './display.js';

const POLL_MS = 3000;
const POLL_ERROR_MS = 6000;
const STALE_MS = 15000;
const REQUEST_TIMEOUT_MS = 8000;

/* ------------------------------------------------------------------ */
/* DOM helpers                                                         */
/* ------------------------------------------------------------------ */

const $ = (sel, root = document) => root.querySelector(sel);

function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (key === 'class') el.className = value;
    else if (key === 'text') el.textContent = value;
    else if (key === 'value') el.value = value;
    else if (key === 'vars') {
      for (const [name, v] of Object.entries(value)) if (v != null) el.style.setProperty(name, v);
    } else if (key.startsWith('on') && typeof value === 'function') {
      el.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (value === true) el.setAttribute(key, '');
    else el.setAttribute(key, String(value));
  }
  append(el, kids);
  return el;
}

function append(el, kids) {
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
}

/** Replace children while keeping scroll position and keyboard focus (by data-key). */
function rebuild(container, ...nodes) {
  const active = document.activeElement;
  const key = active && container.contains(active) ? active.getAttribute('data-key') : null;
  const top = container.scrollTop;
  container.replaceChildren();
  append(container, nodes);
  container.scrollTop = top;
  if (key) {
    const el = container.querySelector(`[data-key="${CSS.escape(key)}"]`);
    if (el) el.focus({ preventScroll: true });
  }
}

function setBusy(btn, busy) {
  if (!btn) return;
  btn.disabled = busy;
  btn.classList.toggle('is-busy', busy);
  btn.setAttribute('aria-busy', busy ? 'true' : 'false');
}

/* ------------------------------------------------------------------ */
/* Data helpers                                                        */
/* ------------------------------------------------------------------ */

const sameId = (a, b) => a != null && b != null && a !== '' && String(a) === String(b);
const str = (v, fallback = '') => (v == null || v === '' ? fallback : String(v));

function cssColor(value) {
  if (typeof value !== 'string') return null;
  const s = value.trim();
  let m = /^#?([0-9a-f]{6})([0-9a-f]{2})?$/i.exec(s);
  if (m) return `#${m[1]}`;
  m = /^#?([0-9a-f])([0-9a-f])([0-9a-f])$/i.exec(s);
  if (m) return `#${m[1]}${m[1]}${m[2]}${m[2]}${m[3]}${m[3]}`;
  if (s && window.CSS && CSS.supports('color', s)) return s;
  return null;
}

function swatch(color, cls = 'swatch') {
  const el = h('span', { class: cls, 'aria-hidden': 'true' });
  const c = cssColor(color);
  if (c) el.style.setProperty('--swatch', c);
  else el.classList.add('is-unknown');
  return el;
}

function percent(value) {
  if (value == null || value === '') return null;
  let n = Number(value);
  if (!Number.isFinite(n)) return null;
  if (n > 0 && n < 1 && !Number.isInteger(n)) n *= 100;
  return Math.max(0, Math.min(100, Math.round(n)));
}

function statusTone(status) {
  const s = str(status).toLowerCase();
  if (/error|fail|fault|stop|abort/.test(s)) return 'err';
  if (/offline|disconnect|unavailable|unknown/.test(s)) return 'off';
  if (/print|run|busy|heat|prepar|slic|pause|load|calib/.test(s)) return 'active';
  if (/finish|done|complete|success/.test(s)) return 'ok';
  return '';
}

function ago(ts) {
  if (!ts) return '';
  const s = Math.max(0, Math.round((Date.now() - ts) / 1000));
  if (s < 60) return `${s}s ago`;
  const m = Math.round(s / 60);
  return m < 60 ? `${m}m ago` : `${Math.round(m / 60)}h ago`;
}

function arr(v) {
  return Array.isArray(v) ? v.filter((x) => x && typeof x === 'object') : [];
}

function normalizeState(raw) {
  if (!raw || typeof raw !== 'object') throw new ApiError('The server sent an unreadable status', 0);
  return {
    demo: raw.demo === true,
    printers: arr(raw.printers).map((p) => ({
      ...p,
      ams: arr(p.ams).map((a) => ({ ...a, slots: arr(a.slots) })),
    })),
    spools: arr(raw.spools),
    locations: arr(raw.locations),
  };
}

/* ------------------------------------------------------------------ */
/* API                                                                 */
/* ------------------------------------------------------------------ */

class ApiError extends Error {
  constructor(message, status, { ambiguous = false } = {}) {
    super(message);
    this.status = status;
    this.ambiguous = ambiguous; // request may have reached the server
  }
}

/**
 * JSON request. The timeout covers the whole exchange, body read included.
 * For mutating requests, `ambiguous` marks failures where the server may have applied the
 * change anyway: network loss, timeouts, 5xx, and responses that could not be read.
 */
async function api(path, { method = 'GET', body, timeout = REQUEST_TIMEOUT_MS, idempotencyKey } = {}) {
  const mutating = method !== 'GET';
  const headers = { Accept: 'application/json' };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  // lets the server collapse transport-level resends (browsers may replay a POST on a reset socket)
  if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeout);
  try {
    let res;
    try {
      res = await fetch(path, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: ctrl.signal,
        cache: 'no-store',
        credentials: 'same-origin',
      });
    } catch {
      throw new ApiError(ctrl.signal.aborted ? 'The request timed out' : 'Cannot reach the server', 0, { ambiguous: mutating });
    }
    let text;
    try {
      text = await res.text();
    } catch {
      throw new ApiError(ctrl.signal.aborted ? 'The request timed out' : 'The server response was cut off', res.status, { ambiguous: mutating });
    }
    let payload = null;
    let unreadable = false;
    if (text) {
      try {
        payload = JSON.parse(text);
      } catch {
        unreadable = true;
      }
    }
    if (!res.ok) {
      const detail = payload && [payload.error, payload.message, payload.detail].find((v) => typeof v === 'string' && v.trim());
      throw new ApiError(detail || `Server error (${res.status})`, res.status, { ambiguous: mutating && res.status >= 500 });
    }
    if (unreadable && mutating) {
      throw new ApiError('The server response could not be read', res.status, { ambiguous: true });
    }
    return payload;
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Request identifier for Idempotency-Key (deduplication only, not a credential).
 * crypto.randomUUID exists only in secure contexts (HTTPS/localhost); on a plain-HTTP LAN
 * kiosk fall back to an RFC 4122 v4 UUID built from crypto.getRandomValues, which is
 * available in insecure contexts too. Never throws.
 */
function newRequestKey() {
  const c = globalThis.crypto;
  try {
    if (c && typeof c.randomUUID === 'function') return c.randomUUID();
  } catch {
    /* fall through */
  }
  const bytes = new Uint8Array(16);
  try {
    c.getRandomValues(bytes);
  } catch {
    // Last resort for very old engines; uniqueness is all a dedupe key needs.
    for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
  bytes[8] = (bytes[8] & 0x3f) | 0x80; // RFC 4122 variant
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

/** Status codes where the server definitely rejected the input and nothing was stored. */
const isValidationReject = (err) => err instanceof ApiError && !err.ambiguous && (err.status === 400 || err.status === 422);

/* ------------------------------------------------------------------ */
/* State + polling                                                     */
/* ------------------------------------------------------------------ */

const state = {
  data: null,
  signature: '',
  error: null,
  lastOk: 0,
  view: 'machines',
};

let pollTimer = 0;
let pollInFlight = false;
let pollAgain = false;

async function poll() {
  clearTimeout(pollTimer);
  if (pollInFlight) {
    pollAgain = true;
    return;
  }
  pollInFlight = true;
  try {
    const data = normalizeState(await api('/api/state'));
    state.error = null;
    state.lastOk = Date.now();
    applyState(data);
    observeDisplay(data.printers);
  } catch (err) {
    state.error = err;
    if (!state.data) renderMachines();
    observeDisplay(null);
  } finally {
    pollInFlight = false;
    renderConn();
    if (pollAgain) {
      pollAgain = false;
      poll();
    } else if (!document.hidden) {
      pollTimer = setTimeout(poll, state.error ? POLL_ERROR_MS : POLL_MS);
    }
  }
}

function refreshSoon() {
  poll();
}

function applyState(data) {
  const sig = JSON.stringify(data);
  if (sig === state.signature) return;
  state.signature = sig;
  state.data = data;
  renderMachines();
  renderInventory();
  renderLocations();
  if (current && current.live && !current.busy) {
    const active = document.activeElement;
    // never rebuild under someone's fingers while they type in the sheet
    if (!(active && sheetEl.contains(active) && isEditable(active))) renderSheet();
  }
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearTimeout(pollTimer);
  else poll();
});

const find = {
  printer: (id) => state.data?.printers.find((p) => sameId(p.id, id)) || null,
  spool: (id) => state.data?.spools.find((s) => sameId(s.id, id)) || null,
  location: (id) => state.data?.locations.find((l) => sameId(l.id, id)) || null,
  ams(printerId, amsId) {
    const printers = state.data?.printers || [];
    for (const p of printers) {
      if (printerId != null && !sameId(p.id, printerId)) continue;
      const ams = p.ams.find((a) => sameId(a.id, amsId));
      if (ams) return { printer: p, ams };
    }
    return null;
  },
};

function slotLabel(ams, slot, index) {
  return unitSlotLabel(ams, slot, index);
}

/** Label for a slot addressed by (printer, amsId, upstream slot value). */
function slotLabelAt(printer, amsId, value) {
  const ams = printer?.ams.find((a) => sameId(a.id, amsId));
  if (!ams) return 'slot';
  const index = ams.slots.findIndex((s) => sameId(s.slot, value));
  return index >= 0 ? slotLabel(ams, ams.slots[index], index) : 'slot';
}

/** Where a spool currently lives. */
function placement(spool) {
  if (!spool || !state.data) return null;
  for (const printer of state.data.printers) {
    for (const ams of printer.ams) {
      const index = ams.slots.findIndex((s) => sameId(s.spoolId, spool.id));
      if (index >= 0) return { type: 'slot', printer, ams, slot: ams.slots[index], index };
    }
  }
  const loc = find.location(spool.location) || state.data.locations.find((l) => l.name != null && l.name === spool.location);
  if (loc) return { type: 'location', location: loc };
  if (spool.location != null && spool.location !== '') return { type: 'text', text: String(spool.location) };
  return null;
}

function placementText(pl) {
  if (!pl) return 'Not placed';
  if (pl.type === 'slot') return `${str(pl.printer.name, 'Printer')} · ${slotLabel(pl.ams, pl.slot, pl.index)}`;
  if (pl.type === 'location') return str(pl.location.name, 'Bin');
  return pl.text;
}

function spoolsIn(location) {
  if (!state.data) return [];
  return state.data.spools.filter((s) => {
    const pl = placement(s);
    return pl && pl.type === 'location' && sameId(pl.location.id, location.id);
  });
}

function spoolTitle(spool) {
  return str(spool?.name, 'Unnamed spool');
}

/* ------------------------------------------------------------------ */
/* Top bar                                                             */
/* ------------------------------------------------------------------ */

const connEl = $('#conn');
const connText = $('.conn-text', connEl);
const connAge = $('.conn-age', connEl);

function renderConn() {
  let mode = '';
  let text = 'Connecting…';
  let age = '';
  const stale = state.data && Date.now() - state.lastOk > STALE_MS;
  if (state.error) {
    mode = 'offline';
    text = state.data ? 'Offline' : 'No connection';
    age = state.lastOk ? ago(state.lastOk) : '';
  } else if (stale) {
    mode = 'offline';
    text = 'Stale';
    age = ago(state.lastOk);
  } else if (state.data?.demo) {
    mode = 'demo';
    text = 'Demo data';
  } else if (state.data) {
    mode = 'live';
    text = 'Live';
  }
  connEl.dataset.state = mode;
  document.body.dataset.conn = mode;
  if (connText.textContent !== text) connText.textContent = text;
  connAge.textContent = age;
  connEl.title = state.error ? state.error.message : '';
}

setInterval(renderConn, 1000);

for (const tab of document.querySelectorAll('.tab')) {
  tab.addEventListener('click', () => setView(tab.dataset.view));
}

function setView(view) {
  state.view = view;
  for (const tab of document.querySelectorAll('.tab')) {
    if (tab.dataset.view === view) tab.setAttribute('aria-current', 'page');
    else tab.removeAttribute('aria-current');
  }
  for (const name of ['machines', 'inventory', 'locations']) {
    $(`#view-${name}`).hidden = name !== view;
  }
}

$('#add-spool').addEventListener('click', () => openWizard());
$('#open-settings').addEventListener('click', () => openSettings());

/* ------------------------------------------------------------------ */
/* Machines view                                                       */
/* ------------------------------------------------------------------ */

const machinesEl = $('#view-machines');
const thumbCache = new Map(); // printer id -> { src, el }

function statePanel({ title, text, error = false, action }) {
  return h('div', { class: `state-panel${error ? ' is-error' : ''}`, role: error ? 'alert' : null },
    error ? null : h('div', { class: 'spinner', 'aria-hidden': 'true' }),
    h('h2', { text: title }),
    text ? h('p', { text }) : null,
    action || null);
}

function renderMachines() {
  if (!state.data) {
    if (state.error) {
      rebuild(machinesEl, statePanel({
        title: 'Cannot reach the workshop server',
        text: `${state.error.message}. Retrying automatically.`,
        error: true,
        action: h('button', { type: 'button', class: 'btn btn-primary', onclick: () => poll(), text: 'Retry now' }),
      }));
    } else {
      rebuild(machinesEl,
        h('div', { class: 'skeleton', 'aria-hidden': 'true' }),
        h('div', { class: 'skeleton', 'aria-hidden': 'true' }),
        h('p', { class: 'sr-only', text: 'Loading printers' }));
    }
    return;
  }
  machinesEl.setAttribute('aria-busy', 'false');
  const { printers } = state.data;
  if (!printers.length) {
    rebuild(machinesEl, statePanel({ title: 'No printers reported', text: 'The server is reachable but lists no printers.', error: true }));
    return;
  }
  rebuild(machinesEl, printers.map((p) => machineCard(p)));
}

function thumbnail(printer) {
  const src = typeof printer.thumbnail === 'string' && printer.thumbnail.trim() ? printer.thumbnail.trim() : null;
  const box = h('div', { class: 'thumb' });
  if (!src) {
    box.textContent = 'No preview';
    return box;
  }
  const key = String(printer.id);
  let cached = thumbCache.get(key);
  if (!cached || cached.src !== src) {
    const img = h('img', { alt: `Preview of current job on ${str(printer.name, 'printer')}`, decoding: 'async', draggable: 'false' });
    cached = { src, el: img, failed: false };
    img.addEventListener('error', () => {
      cached.failed = true;
      const parent = img.parentElement;
      if (parent) parent.replaceChildren(document.createTextNode('Preview unavailable'));
    });
    img.src = src;
    thumbCache.set(key, cached);
  }
  if (cached.failed) box.textContent = 'Preview unavailable';
  else box.append(cached.el);
  return box;
}

function machineCard(printer) {
  const pct = percent(printer.progress);
  const tone = statusTone(printer.status);
  const job = str(printer.job);
  return h('article', { class: 'machine', 'aria-label': str(printer.name, 'Printer') },
    h('header', { class: 'machine-head' },
      h('h2', { class: 'machine-name', text: str(printer.name, 'Printer') }),
      h('span', { class: 'chip', 'data-tone': tone || null, text: str(printer.status, 'Unknown') })),
    h('div', { class: 'job' },
      thumbnail(printer),
      h('div', { class: 'job-info' },
        h('span', { class: 'label', text: 'Current job' }),
        h('div', { class: `job-name${job ? '' : ' is-empty'}`, text: job || 'No active job' }),
        pct == null || (!job && pct === 0) ? null : [
          h('div', { class: 'progress-row' },
            h('span', { class: 'label', text: 'Progress' }),
            h('span', { class: 'progress-pct', text: `${pct}%` })),
          h('div', { class: 'bar', role: 'progressbar', 'aria-label': 'Print progress', 'aria-valuemin': 0, 'aria-valuemax': 100, 'aria-valuenow': pct },
            h('span', { style: `width:${pct}%` })),
        ])),
    h('div', { class: 'ams-list' },
      printer.ams.length
        ? amsBlocks(printer, {
          onSlot: (ams, slot, index, cell) => onMachineSlot(printer, ams, slot, index, cell),
        })
        : h('p', { class: 'no-ams', text: 'No AMS units reported for this printer.' })));
}

/**
 * All unit blocks for a printer, shared by the dashboard and both destination
 * flows. A 3-high rack absorbs the external unit (bypass chips inline); without
 * a rack the external unit is its own block. onSlot(ams, slot, index, cell) always
 * receives the effective unit (e.g. ams 255 for a bypass tile) and its real slot;
 * rack tiles also pass their cell so callers can offer the bypass choice.
 */
function amsBlocks(printer, { onSlot, confirmKey = null, targetAmsId = null }) {
  return planUnits(printer.ams).map((unit) => amsBlock(printer, unit, {
    onSlot, confirmKey, target: unitMatches(unit, targetAmsId),
  }));
}

function amsBlock(printer, unit, { onSlot, confirmKey = null, target = false }) {
  const { ams } = unit;
  const isRackUnit = unit.kind === 'rack';
  const tiles = isRackUnit
    ? unit.cells.map((cell) => {
      const el = cell.kind === 'missing'
        ? missingSlot(printer, ams, cell.position)
        : slotButton(printer, cell.ams, cell.slot, cell.position - 1, {
          onClick: () => onSlot(cell.ams, cell.slot, cell.position - 1, cell),
          confirm: confirmKey === slotKey(printer, cell.ams, cell.slot),
          bypass: cell.kind === 'external',
        });
      el.style.gridColumn = `${cell.column} / span 2`;
      el.style.gridRow = cell.row === 'top' ? '1' : '2';
      el.dataset.position = String(cell.position);
      return el;
    })
    : ams.slots.map((slot, index) => slotButton(printer, ams, slot, index, {
      onClick: () => onSlot(ams, slot, index),
      confirm: confirmKey === slotKey(printer, ams, slot),
    }));
  const emptyCount = isRackUnit
    ? unit.cells.filter((c) => c.kind !== 'missing' && !slotOccupied(c.slot)).length
    : ams.slots.filter((s) => !slotOccupied(s)).length;
  return h('section', {
    class: `ams${isRackUnit ? ' ams-rack' : ''}${target ? ' is-target' : ''}`,
    'data-ams': `${printer.id}::${ams.id}`,
    'aria-label': `${str(printer.name, 'Printer')} ${str(ams.name, isRackUnit ? 'Rack' : 'AMS')}`,
  },
  h('div', { class: 'ams-head' },
    h('span', { class: 'label ams-name', text: str(ams.name, isRackUnit ? 'Rack' : 'AMS') }),
    h('span', { class: 'label', text: `${emptyCount} empty` })),
  tiles.length
    ? h('div', { class: isRackUnit ? 'slots rack-grid' : 'slots' }, tiles)
    : h('p', { class: 'no-ams', text: 'No slots reported.' }));
}

const slotKey = (printer, ams, slot) => `slot::${printer.id}::${ams.id}::${slot.slot}`;
const slotOccupied = (slot) => slot.spoolId != null || !!slot.name;

function slotButton(printer, ams, slot, index, { onClick, confirm = false, bypass = false }) {
  const spool = slot.spoolId != null ? find.spool(slot.spoolId) : null;
  const name = str(slot.name, spool ? spoolTitle(spool) : '');
  const color = slot.color || spool?.color;
  const empty = !slotOccupied(slot);
  const btn = h('button', {
    type: 'button',
    class: `slot${empty ? ' is-empty' : ''}${confirm ? ' is-confirm' : ''}${bypass ? ' is-bypass' : ''}`,
    'data-key': slotKey(printer, ams, slot),
    'data-ams-id': String(ams.id),
    'data-slot': String(slot.slot),
    'aria-label': `${str(printer.name, 'Printer')}, ${slotLabel(ams, slot, index)}: ${empty ? 'empty' : name}${confirm ? '. Tap again to replace' : ''}`,
    onclick: onClick,
  },
  h('span', { class: 'slot-dot', 'aria-hidden': 'true' }),
  h('span', { class: 'slot-top', 'aria-hidden': 'true' },
    h('span', { class: 'slot-num', text: String(displayPosition(ams, slot, index)).padStart(2, '0') }),
    bypass ? h('span', { class: 'slot-ext', text: 'EXT' }) : null),
  h('span', { class: 'slot-name', text: confirm ? 'Tap to replace' : (empty ? 'Empty' : name || 'Loaded'), 'aria-hidden': 'true' }));
  const c = empty ? null : cssColor(color);
  if (c) btn.style.setProperty('--swatch', c);
  return btn;
}

function missingSlot(printer, rack, position) {
  return h('button', {
    type: 'button',
    class: 'slot is-empty is-missing',
    disabled: true,
    'aria-label': `${str(printer.name, 'Printer')}, ${str(rack.name, 'Rack')} · slot ${position}: not reported`,
  },
  h('span', { class: 'slot-top', 'aria-hidden': 'true' },
    h('span', { class: 'slot-num', text: String(position).padStart(2, '0') })),
  h('span', { class: 'slot-name', text: 'No slot', 'aria-hidden': 'true' }));
}

function onMachineSlot(printer, ams, slot, index, cell) {
  if (slot.spoolId != null && find.spool(slot.spoolId)) openSpoolSheet(slot.spoolId);
  else openTargetSheet({ printerId: printer.id, amsId: ams.id, slot: initialTarget(ams, slot, index, cell) });
}

/**
 * Target for a tapped tile. A bypass tile (empty AMS slot + active external
 * input) starts on its preferred destination; the sheet lets the operator switch.
 */
function initialTarget(ams, slot, index, cell) {
  const pick = cell?.kind === 'external' ? cellChoices(cell).find((c) => c.preferred) : null;
  return pick
    ? { amsId: pick.ams.id, value: pick.slot.slot, index: pick.index }
    : { amsId: ams.id, value: slot.slot, index };
}

/** Two-way AMS / external choice buttons for a bypass position. */
function bypassChoice(choices, { isOn, onPick, confirmKey = null, printer = null, disabled = false }) {
  return h('div', { class: 'seg bypass-choice', role: 'group', 'aria-label': 'Load into' }, choices.map((c) => {
    const confirming = printer && confirmKey === slotKey(printer, c.ams, c.slot);
    return h('button', {
      type: 'button',
      class: `seg-btn bypass-opt${confirming ? ' is-confirm' : ''}`,
      'aria-pressed': isOn(c) ? 'true' : 'false',
      'data-choice': c.kind,
      'data-ams-id': String(c.ams.id),
      'data-slot': String(c.slot.slot),
      disabled,
      onclick: () => onPick(c),
    },
    h('span', { class: 'bypass-opt-label', text: c.label }),
    h('span', { class: 'bypass-opt-sub', text: confirming ? 'Tap again to replace' : (slotOccupied(c.slot) ? str(c.slot.name, 'Loaded') : 'Empty') }));
  }));
}

/* ------------------------------------------------------------------ */
/* Inventory + locations views                                         */
/* ------------------------------------------------------------------ */

const invList = $('#inv-list');
const locList = $('#loc-list');
const invSearch = $('#inv-search');
const invSortEl = $('#inv-sort');
invSearch.addEventListener('input', () => renderInventory());

// Inventory sort: Name / Location / Spool #. Tap picks a column ascending,
// tapping the active one flips it. Persisted across reloads.
let invSort = loadSort();
const SORT_LABELS = { name: 'Name', location: 'Location', id: 'Spool #' };

function renderSortControl() {
  for (const btn of invSortEl.querySelectorAll('.sort-btn')) {
    const key = btn.dataset.sort;
    const active = key === invSort.key;
    const dirWord = invSort.dir === 'asc' ? 'ascending' : 'descending';
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    btn.dataset.dir = active ? invSort.dir : '';
    $('.sort-arrow', btn).textContent = active ? (invSort.dir === 'asc' ? '↑' : '↓') : '';
    $('.sort-state', btn).textContent = active ? `, sorted ${dirWord}` : '';
  }
}

(function buildSortControl() {
  // A press that travels like a drag is not a tap: never let it toggle the sort.
  let down = null;
  rebuild(invSortEl, SORT_KEYS.map((key) => h('button', {
    type: 'button', class: 'sort-btn', 'data-sort': key, 'aria-pressed': 'false',
    onpointerdown: (e) => { down = { x: e.clientX, y: e.clientY, moved: false }; },
    onpointermove: (e) => {
      if (down && Math.hypot(e.clientX - down.x, e.clientY - down.y) >= PAN_DEFAULTS.threshold) down.moved = true;
    },
    onclick: (e) => {
      const dragged = down?.moved;
      down = null;
      if (dragged) { e.preventDefault(); return; }
      invSort = nextSort(invSort, key);
      saveSort(invSort);
      renderSortControl();
      renderInventory();
    },
  },
  h('span', { class: 'sort-name', text: SORT_LABELS[key] }),
  h('span', { class: 'sort-arrow', 'aria-hidden': 'true' }),
  h('span', { class: 'sr-only sort-state' }))));
  renderSortControl();
})();

// labwc on the Pi can deliver the touchscreen as an emulated mouse; let a mouse
// drag pan whatever scroll container is under the finger (lists, sheets,
// pickers, the machines view), including ones created later. Native touch,
// wheel and keyboard scrolling are untouched.
attachGlobalDragPan(document);

// Polls replace state whenever anything changes (printer progress, temps...).
// Only rebuild a list when what it displays changed, so a scroll, drag or tap in
// progress is not disturbed by unrelated printer activity.
const listSignatures = new WeakMap();

function rebuildIfChanged(container, signature, build) {
  const sig = JSON.stringify(signature);
  if (listSignatures.get(container) === sig) return;
  listSignatures.set(container, sig);
  rebuild(container, build());
}

function matches(spool, query) {
  if (!query) return true;
  const pl = placement(spool);
  const hay = [spool.name, spool.material, spool.color, pl ? placementText(pl) : '', spoolNumber(spool.id)].map((v) => str(v).toLowerCase()).join(' ');
  return query.toLowerCase().split(/\s+/).filter(Boolean).every((t) => hay.includes(t));
}

function sortedSpools() {
  return [...(state.data?.spools || [])].sort((a, b) => spoolTitle(a).localeCompare(spoolTitle(b), undefined, { numeric: true }));
}

function inventorySorted() {
  return sortSpools(state.data?.spools || [], invSort, {
    title: spoolTitle,
    place: (spool) => { const pl = placement(spool); return pl ? placementText(pl) : null; },
  });
}

function spoolRowContent(spool, { number = false } = {}) {
  const pl = placement(spool);
  return [
    number ? h('span', { class: 'row-num', text: spoolNumber(spool.id) }) : null,
    swatch(spool.color),
    h('span', { class: 'row-text' },
      h('span', { class: 'row-title', text: spoolTitle(spool) }),
      h('span', { class: 'row-sub' },
        h('span', { class: pl?.type === 'slot' ? 'in-printer' : null, text: placementText(pl) }))),
    h('span', { class: 'row-meta', text: str(spool.material, '—') }),
  ];
}

function renderInventory() {
  const countEl = $('#inv-count');
  const empty = (text) => rebuildIfChanged(invList, ['empty', text], () => h('li', { class: 'empty-row', text }));
  if (!state.data) {
    countEl.textContent = '';
    empty(state.error ? 'Inventory unavailable while offline.' : 'Loading inventory…');
    return;
  }
  const query = invSearch.value.trim();
  const all = inventorySorted();
  const list = all.filter((s) => matches(s, query));
  countEl.textContent = query ? `${list.length} of ${all.length}` : String(all.length);
  if (!all.length) {
    empty('No spools yet. Tap “Add spool” to register one.');
    return;
  }
  if (!list.length) {
    empty(`No spools match “${query}”.`);
    return;
  }
  const signature = list.map((spool) => {
    const pl = placement(spool);
    return [String(spool.id), spoolTitle(spool), str(spool.color), str(spool.material), placementText(pl), pl?.type || ''];
  });
  rebuildIfChanged(invList, ['rows', invSort.key, invSort.dir, signature], () => list.map((spool) => h('li', { class: 'row' },
    h('button', { type: 'button', class: 'row-main', 'data-key': `inv::${spool.id}`, onclick: () => openSpoolSheet(spool.id) },
      spoolRowContent(spool, { number: true })),
    labelButton('spool', spool.id, spoolTitle(spool)))));
}

function renderLocations() {
  const listEl = locList;
  const countEl = $('#loc-count');
  const empty = (text) => rebuildIfChanged(listEl, ['empty', text], () => h('li', { class: 'empty-row', text }));
  if (!state.data) {
    countEl.textContent = '';
    empty(state.error ? 'Locations unavailable while offline.' : 'Loading locations…');
    return;
  }
  const locs = [...state.data.locations].sort((a, b) => str(a.name).localeCompare(str(b.name), undefined, { numeric: true }));
  countEl.textContent = String(locs.length);
  if (!locs.length) {
    empty('No storage locations are configured on the server.');
    return;
  }
  const counts = new Map(locs.map((loc) => [loc, spoolsIn(loc).length]));
  const signature = locs.map((loc) => [String(loc.id), str(loc.name, 'Unnamed bin'), counts.get(loc)]);
  rebuildIfChanged(listEl, ['rows', signature], () => locs.map((loc) => {
    const n = counts.get(loc);
    return h('li', { class: 'row' },
      h('button', { type: 'button', class: 'row-main', 'data-key': `loc::${loc.id}`, onclick: () => openLocationSheet(loc.id) },
        h('span', { class: 'bin-icon', 'aria-hidden': 'true' }),
        h('span', { class: 'row-text' },
          h('span', { class: 'row-title', text: str(loc.name, 'Unnamed bin') }),
          h('span', { class: 'row-sub', text: n === 1 ? '1 spool' : `${n} spools` }))),
      labelButton('location', loc.id, str(loc.name, 'bin')));
  }));
}

function labelButton(kind, id, name) {
  return h('button', {
    type: 'button',
    class: 'btn btn-sm',
    'data-key': `label::${kind}::${id}`,
    'aria-label': `Reprint label for ${name}`,
    onclick: (e) => printLabel(kind, id, name, e.currentTarget),
    text: 'Reprint label',
  });
}

const labelsInFlight = new Set();

// The label agent may hold a print for up to 60s (driver limit); wait a little longer than that.
const LABEL_TIMEOUT_MS = 75000;

function sendLabel(kind, id) {
  return api('/api/labels', { method: 'POST', body: { kind, id }, timeout: LABEL_TIMEOUT_MS });
}

/** Network loss, timeout or cut-off reply: the agent may already be printing. */
const labelUncertain = (err) => err instanceof ApiError && err.ambiguous && !(err.status >= 500);
const CHECK_PRINTER = 'Check the printer before retrying';

async function printLabel(kind, id, name, btn) {
  const key = `${kind}::${id}`;
  if (labelsInFlight.has(key)) return false;
  labelsInFlight.add(key);
  setBusy(btn, true);
  try {
    await sendLabel(kind, id);
    toast(`Label sent for ${name}`, 'ok');
    return true;
  } catch (err) {
    const msg = labelUncertain(err)
      ? `Label for ${name} may have printed (${err.message}). ${CHECK_PRINTER}.`
      : `Label for ${name} failed: ${err.message}`;
    toast(msg, 'err', {
      action: { label: 'Retry', run: () => printLabel(kind, id, name, null) },
    });
    return false;
  } finally {
    labelsInFlight.delete(key);
    if (btn && btn.isConnected) setBusy(btn, false);
  }
}

/* ------------------------------------------------------------------ */
/* Toasts + scan flash                                                 */
/* ------------------------------------------------------------------ */

const toastsEl = $('#toasts');

function toast(message, tone = 'info', { action, timeout } = {}) {
  const el = h('div', { class: 'toast', 'data-tone': tone },
    h('span', { class: 'toast-msg', text: message }));
  let timer = 0;
  const close = () => {
    clearTimeout(timer);
    el.remove();
  };
  if (action) {
    el.append(h('button', {
      type: 'button',
      class: 'btn btn-sm',
      text: action.label,
      onclick: () => {
        close();
        action.run();
      },
    }));
  }
  toastsEl.append(el);
  while (toastsEl.children.length > 3) toastsEl.firstElementChild.remove();
  timer = setTimeout(close, timeout ?? (tone === 'err' ? 8000 : 3500));
}

const flashEl = $('#scan-flash');
function flash() {
  flashEl.classList.remove('is-on');
  void flashEl.offsetWidth;
  flashEl.classList.add('is-on');
}

/* ------------------------------------------------------------------ */
/* Sheet (modal) controller                                            */
/* ------------------------------------------------------------------ */

const appEl = $('#app');
const scrimEl = $('#scrim');
const sheetEl = $('#sheet');
const sheetTitle = $('#sheet-title');
const sheetSteps = $('#sheet-steps');
const sheetBody = $('#sheet-body');
const sheetFoot = $('#sheet-foot');
const sheetClose = $('#sheet-close');

/** current controller: { title(), body(), foot?(), steps?(), mode, inWizard, live, busy, compact, dismissible, onRoute?(route) } */
let current = null;
let returnFocus = null;
let sheetSerial = 0; // bumps whenever a sheet opens, is replaced, or closes

/**
 * Identity of the workflow a scan belongs to: sheet instance, the controller's own
 * target/step key, and the page. A scan result is only applied if this is unchanged.
 */
function scanContext() {
  return [sheetSerial, current ? (current.scanKey ? current.scanKey() : 'sheet') : 'none', state.view].join('|');
}

function showSheet(ctrl) {
  const wasOpen = !!current;
  sheetSerial += 1;
  current = ctrl;
  if (!wasOpen) {
    returnFocus = document.activeElement;
    scrimEl.hidden = false;
    appEl.inert = true;
  }
  sheetBody.scrollTop = 0;
  renderSheet();
  sheetTitle.focus({ preventScroll: true });
}

function renderSheet() {
  if (!current) return;
  sheetTitle.textContent = current.title();
  sheetEl.classList.toggle('is-compact', !!current.compact);
  sheetEl.classList.toggle('is-settings', !!current.settings);
  const steps = current.steps ? current.steps() : null;
  if (steps) {
    rebuild(sheetSteps, steps.labels.map((label, i) => {
      const s = i < steps.index ? 'done' : i === steps.index ? 'current' : 'todo';
      return h('li', { class: 'step', 'data-state': s, 'aria-current': s === 'current' ? 'step' : null },
        h('span', { class: 'step-n', 'aria-hidden': 'true', text: s === 'done' ? '✓' : String(i + 1) }),
        h('span', { text: label }));
    }));
  } else sheetSteps.replaceChildren();
  rebuild(sheetBody, current.body());
  rebuild(sheetFoot, current.foot ? current.foot() : []);
  sheetClose.disabled = !!current.busy;
}

function closeSheet({ force = false } = {}) {
  if (!current) return;
  if (current.busy && !force) return;
  const closing = current;
  current = null;
  sheetSerial += 1;
  if (closing.onClose) closing.onClose();
  scrimEl.hidden = true;
  appEl.inert = false;
  sheetBody.replaceChildren();
  sheetFoot.replaceChildren();
  if (returnFocus && returnFocus.isConnected) returnFocus.focus({ preventScroll: true });
  returnFocus = null;
}

sheetClose.addEventListener('click', () => closeSheet());
scrimEl.addEventListener('click', (e) => {
  if (e.target === scrimEl && current?.dismissible) closeSheet();
});
document.addEventListener('keydown', (e) => {
  if (!current) return;
  if (e.key === 'Escape') {
    e.preventDefault();
    closeSheet();
    return;
  }
  if (e.key === 'Tab') {
    const items = [...sheetEl.querySelectorAll('button, input, select, [tabindex]:not([tabindex="-1"])')]
      .filter((el) => !el.disabled && el.offsetParent !== null);
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    if (e.shiftKey && (document.activeElement === first || !sheetEl.contains(document.activeElement))) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  }
});

function scanHint(text) {
  return h('div', { class: 'scan-hint' }, h('span', { class: 'scan-icon', 'aria-hidden': 'true' }), h('span', { text }));
}

function loadingBlock(text) {
  return h('div', { class: 'state-panel' }, h('div', { class: 'spinner', 'aria-hidden': 'true' }), h('p', { text }));
}

function spoolSummary(spool, extra) {
  return h('div', { class: 'summary' },
    swatch(spool.color),
    h('div', { class: 'summary-text' },
      h('div', { class: 'summary-title', text: spoolTitle(spool) }),
      h('div', { class: 'summary-sub', text: [validBrand(spool.brand), str(spool.material), placementText(placement(spool))].filter(Boolean).join(' · ') })),
    extra || null);
}

/* ------------------------------------------------------------------ */
/* Destination picker (printer slot or bin) for a given spool          */
/* ------------------------------------------------------------------ */

function destinationPicker({ getSpool, onDone }) {
  const st = { printerId: null, amsId: null, confirm: null, choice: null, busy: false };

  function ensurePrinter() {
    const printers = state.data?.printers || [];
    if (st.printerId != null && !find.printer(st.printerId)) st.printerId = null;
    if (st.printerId == null && printers.length === 1) st.printerId = printers[0].id;
  }

  function selectPrinter(printerId, amsId = null) {
    if (st.busy) return; // keep the pending choice intact until the save settles
    st.printerId = printerId;
    st.amsId = amsId;
    st.confirm = null;
    st.choice = null;
    renderSheet();
    const blockId = amsId != null ? unitIdFor(find.printer(printerId)?.ams, amsId) : null;
    const target = amsId != null
      ? sheetBody.querySelector(`[data-ams="${CSS.escape(`${printerId}::${blockId}`)}"]`)
      : sheetBody.querySelector('.dest-slots');
    if (target) target.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  }

  async function assign(body, desc) {
    if (st.busy) return;
    const spool = getSpool();
    st.busy = true;
    renderSheet();
    try {
      await api('/api/assign', { method: 'POST', body });
      toast(`${spoolTitle(spool)} → ${desc}`, 'ok');
      refreshSoon();
      st.busy = false;
      onDone(desc);
    } catch (err) {
      st.busy = false;
      toast(`Could not move ${spoolTitle(spool)}: ${err.message}`, 'err');
    } finally {
      if (current) renderSheet();
    }
  }

  function tapSlot(printer, ams, slot, index, cell = null) {
    const spool = getSpool();
    if (!spool || st.busy) return;
    if (cell?.kind === 'external' && cellChoices(cell).length > 1) {
      // Bypass tile over an empty AMS slot: ask which path to load.
      st.choice = st.choice === cell.position ? null : cell.position;
      st.confirm = null;
      renderSheet();
      const panel = sheetBody.querySelector('.bypass-panel');
      if (panel) panel.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      return;
    }
    if (sameId(slot.spoolId, spool.id)) {
      toast('That spool is already in this slot', 'info');
      return;
    }
    const key = slotKey(printer, ams, slot);
    if (slotOccupied(slot) && st.confirm !== key) {
      st.confirm = key;
      renderSheet();
      return;
    }
    assign({ spoolId: spool.id, printerId: printer.id, amsId: ams.id, slot: slot.slot },
      `${str(printer.name, 'printer')} · ${slotLabel(ams, slot, index)}`);
  }

  function tapLocation(loc) {
    const spool = getSpool();
    if (!spool || st.busy) return;
    const pl = placement(spool);
    if (pl?.type === 'location' && sameId(pl.location.id, loc.id)) {
      toast(`Already stored in ${str(loc.name, 'this bin')}`, 'info');
      return;
    }
    assign({ spoolId: spool.id, locationId: loc.id }, str(loc.name, 'bin'));
  }

  function onRoute(route) {
    if (st.busy) return false;
    if (route.action === 'pickPrinter') {
      const p = find.printer(route.printerId);
      if (p) selectPrinter(p.id);
      else toast('That printer is not connected to this kiosk', 'warn');
      return true;
    }
    if (route.action === 'pickAms') {
      const hit = find.ams(route.printerId, route.amsId);
      if (hit) selectPrinter(hit.printer.id, hit.ams.id);
      else toast('That AMS is not connected to this kiosk', 'warn');
      return true;
    }
    if (route.action === 'placeAt') {
      const loc = find.location(route.locationId);
      if (loc) tapLocation(loc);
      else toast('Unknown bin — refresh and try again', 'warn');
      return true;
    }
    return false;
  }

  function choicePanel(printer) {
    if (st.choice == null) return null;
    const cell = planUnits(printer.ams).flatMap((u) => (u.kind === 'rack' ? u.cells : []))
      .find((c) => c.position === st.choice && c.kind === 'external');
    const choices = cell ? cellChoices(cell) : [];
    if (choices.length < 2) {
      st.choice = null;
      return null;
    }
    return h('div', { class: 'bypass-panel' },
      h('div', { class: 'bypass-panel-head' },
        h('span', { class: 'label', text: `Position ${cell.position}: load into` }),
        h('button', {
          type: 'button', class: 'btn btn-sm btn-ghost', text: 'Cancel', disabled: st.busy,
          onclick: () => { st.choice = null; st.confirm = null; renderSheet(); },
        })),
      bypassChoice(choices, {
        isOn: (c) => c.preferred,
        printer,
        confirmKey: st.confirm,
        disabled: st.busy,
        onPick: (c) => tapSlot(printer, c.ams, c.slot, c.index),
      }));
  }

  function body() {
    if (!state.data) return loadingBlock(state.error ? 'Waiting for the server…' : 'Loading machines…');
    ensurePrinter();
    const spool = getSpool();
    const pl = placement(spool);
    const printers = state.data.printers;
    const selected = find.printer(st.printerId);
    const left = h('div', { class: 'dest-col' },
      h('h3', { class: 'label section-title', text: 'Load into a printer' }),
      printers.length
        ? h('div', { class: 'dest-printers', role: 'group', 'aria-label': 'Printers' }, printers.map((p) => {
          const empty = targetableSlots(p.ams).filter((t) => !slotOccupied(t.slot)).length;
          return h('button', {
            type: 'button', class: 'tile', 'aria-pressed': sameId(p.id, st.printerId) ? 'true' : 'false',
            'data-key': `dest-printer::${p.id}`, disabled: st.busy, onclick: () => selectPrinter(p.id),
          },
          h('span', { class: 'tile-title', text: str(p.name, 'Printer') }),
          h('span', { class: 'tile-sub', text: `${str(p.status, 'Unknown')} · ${empty} empty slot${empty === 1 ? '' : 's'}` }));
        }))
        : h('p', { class: 'no-ams', text: 'No printers available.' }),
      selected
        ? h('div', { class: 'dest-slots' },
          selected.ams.length
            ? amsBlocks(selected, {
              onSlot: (ams, slot, index, cell) => tapSlot(selected, ams, slot, index, cell),
              confirmKey: st.confirm,
              targetAmsId: st.amsId,
            })
            : h('p', { class: 'no-ams', text: 'This printer reports no AMS units.' }),
          choicePanel(selected))
        : printers.length > 1 ? h('p', { class: 'hint', text: 'Choose a printer to see its slots.' }) : null);
    const locs = state.data.locations;
    const right = h('div', { class: 'dest-col' },
      h('h3', { class: 'label section-title', text: 'Store in a bin' }),
      locs.length
        ? h('div', { class: 'loc-list', role: 'group', 'aria-label': 'Storage bins' }, locs.map((loc) => {
          const here = pl?.type === 'location' && sameId(pl.location.id, loc.id);
          return h('button', {
            type: 'button', class: `loc-btn${here ? ' is-current' : ''}`, 'data-key': `dest-loc::${loc.id}`,
            disabled: st.busy, onclick: () => tapLocation(loc),
          },
          h('span', { class: 'bin-icon', 'aria-hidden': 'true' }),
          h('span', { class: 'tile-title', text: str(loc.name, 'Unnamed bin') }),
          h('span', { class: 'tile-sub', text: here ? 'Current' : `${spoolsIn(loc).length} here` }));
        }))
        : h('p', { class: 'no-ams', text: 'No bins configured.' }));
    return [
      scanHint(st.busy ? 'Saving…' : 'Scan a printer, AMS or bin label — or tap a destination below.'),
      h('div', { class: 'dest', style: 'margin-top:12px' }, left, right),
    ];
  }

  return { body, onRoute, get busy() { return st.busy; } };
}

/* ------------------------------------------------------------------ */
/* Spool picker (search + scan) for a given destination                */
/* ------------------------------------------------------------------ */

function spoolPicker({ exclude = () => false, onPick, actionText = 'Select' }) {
  const input = h('input', {
    type: 'search', placeholder: 'Search spools', autocomplete: 'off', spellcheck: 'false',
    'aria-label': 'Search spools', 'data-key': 'picker-search',
  });
  const list = h('ul', { class: 'picker-list', 'aria-label': 'Spools' });
  let busy = false;
  input.addEventListener('input', () => renderList());

  function renderList() {
    if (!state.data) {
      rebuild(list, h('li', { class: 'empty-row', text: 'Loading spools…' }));
      return;
    }
    const q = input.value.trim();
    const spools = sortedSpools().filter((s) => !exclude(s) && matches(s, q));
    if (!spools.length) {
      rebuild(list, h('li', { class: 'empty-row', text: q ? `No spools match “${q}”.` : 'No spools available.' }));
      return;
    }
    rebuild(list, spools.map((spool) => h('li', { class: 'row' },
      h('button', {
        type: 'button', class: 'row-main', 'data-key': `pick::${spool.id}`, disabled: busy,
        'aria-label': `${actionText}: ${spoolTitle(spool)}, ${str(spool.material)}, ${placementText(placement(spool))}`,
        onclick: () => onPick(spool),
      }, spoolRowContent(spool)))));
  }

  return {
    el() {
      renderList();
      return [h('label', { class: 'search' }, input), list];
    },
    setBusy(v) {
      busy = v;
    },
  };
}

/* ------------------------------------------------------------------ */
/* Spool actions sheet                                                 */
/* ------------------------------------------------------------------ */

function openSpoolSheet(spoolId) {
  const spool0 = find.spool(spoolId);
  if (!spool0) {
    toast('That spool is not in the inventory yet — refreshing', 'warn');
    refreshSoon();
    return;
  }
  let lastKnown = spool0;
  const getSpool = () => (lastKnown = find.spool(spoolId) || lastKnown);
  const dest = destinationPicker({ getSpool, onDone: () => closeSheet({ force: true }) });
  showSheet({
    title: () => spoolTitle(getSpool()),
    scanKey: () => `spool:${spoolId}`,
    mode: 'destination',
    inWizard: false,
    live: true,
    dismissible: true,
    get busy() { return dest.busy; },
    body: () => {
      const spool = getSpool();
      return [
        spoolSummary(spool, labelButton('spool', spool.id, spoolTitle(spool))),
        h('div', { style: 'height:12px' }),
        dest.body(),
      ];
    },
    onRoute: (route) => dest.onRoute(route),
  });
}

/* ------------------------------------------------------------------ */
/* Printer / AMS target sheet: choose slot, then choose spool          */
/* ------------------------------------------------------------------ */

function openTargetSheet({ printerId, amsId = null, slot = null }) {
  const st = { printerId, amsId, slot, busy: false };
  const picker = spoolPicker({
    actionText: 'Load',
    exclude: (s) => st.slot && find.printer(st.printerId)?.ams.some((a) => sameId(a.id, st.slot.amsId) && a.slots.some((x) => sameId(x.slot, st.slot.value) && sameId(x.spoolId, s.id))),
    onPick: (spool) => loadSpool(spool.id, spool),
  });

  async function loadSpool(spoolId, spool) {
    if (st.busy || !st.slot) return;
    const target = { printerId: st.printerId, ...st.slot };
    const printer = find.printer(target.printerId);
    const where = slotLabelAt(printer, target.amsId, target.value);
    st.busy = true;
    picker.setBusy(true);
    renderSheet();
    try {
      await api('/api/assign', { method: 'POST', body: { spoolId, printerId: target.printerId, amsId: target.amsId, slot: target.value } });
      toast(`${spoolTitle(spool || find.spool(spoolId))} → ${str(printer?.name, 'printer')} · ${where}`, 'ok');
      refreshSoon();
      st.busy = false;
      closeSheet({ force: true });
    } catch (err) {
      st.busy = false;
      picker.setBusy(false);
      toast(`Could not load spool: ${err.message}`, 'err');
      if (current) renderSheet();
    }
  }

  const ctrl = {
    title: () => `Load ${str(find.printer(st.printerId)?.name, 'printer')}`,
    scanKey: () => `target:${st.printerId}:${st.amsId ?? ''}:${st.slot ? `${st.slot.amsId}/${st.slot.value}` : '-'}`,
    get mode() { return st.slot ? 'selectSpool' : 'idle'; },
    inWizard: false,
    live: true,
    dismissible: true,
    get busy() { return st.busy; },
    body() {
      if (!state.data) return loadingBlock('Loading machines…');
      const printer = find.printer(st.printerId);
      if (!printer) return h('div', { class: 'state-panel is-error' }, h('h2', { text: 'Printer not found' }), h('p', { text: 'It may have been removed from the server.' }));
      if (!st.slot) {
        return [
          scanHint('Tap the slot to load, then pick or scan a spool.'),
          h('div', { class: 'dest-slots', style: 'margin-top:12px' },
            printer.ams.length
              ? amsBlocks(printer, {
                targetAmsId: st.amsId,
                onSlot: (ams, slot, index, cell) => {
                  if (st.busy) return;
                  st.slot = initialTarget(ams, slot, index, cell);
                  sheetBody.scrollTop = 0;
                  renderSheet();
                },
              })
              : h('p', { class: 'no-ams', text: 'This printer reports no AMS units.' })),
        ];
      }
      const ams = printer.ams.find((a) => sameId(a.id, st.slot.amsId));
      const slot = ams?.slots.find((s) => sameId(s.slot, st.slot.value));
      const occupant = slot && slotOccupied(slot) ? str(slot.name, spoolTitle(find.spool(slot.spoolId))) : null;
      const bypass = choicesFor(printer.ams, st.slot.amsId, st.slot.value);
      const choices = bypass && bypass.choices.length > 1 ? bypass.choices : null;
      return [
        h('div', { class: 'summary' },
          h('span', { class: 'bin-icon', 'aria-hidden': 'true' }),
          h('div', { class: 'summary-text' },
            h('div', { class: 'summary-title', text: `${str(printer.name, 'Printer')} · ${slotLabelAt(printer, st.slot.amsId, st.slot.value)}` }),
            h('div', { class: 'summary-sub', text: occupant ? `Currently ${occupant} — it will be replaced` : 'Slot is empty' })),
          h('button', { type: 'button', class: 'btn btn-sm', disabled: st.busy, text: 'Change slot', onclick: () => { if (st.busy) return; st.slot = null; renderSheet(); } })),
        choices
          ? h('div', { class: 'bypass-panel' },
            h('span', { class: 'label', text: `Position ${bypass.cell.position}: load into` }),
            bypassChoice(choices, {
              isOn: (c) => sameId(c.ams.id, st.slot.amsId) && sameId(c.slot.slot, st.slot.value),
              disabled: st.busy,
              onPick: (c) => {
                if (st.busy) return;
                st.slot = { amsId: c.ams.id, value: c.slot.slot, index: c.index };
                renderSheet();
              },
            }))
          : null,
        h('div', { style: 'height:12px' }),
        scanHint(st.busy ? 'Saving…' : 'Scan a spool label, or pick one below.'),
        h('div', { style: 'height:12px' }),
        picker.el(),
      ];
    },
    onRoute(route) {
      if (st.busy) return false;
      if (route.action === 'selectSpool') {
        loadSpool(route.spoolId, find.spool(route.spoolId));
        return true;
      }
      if ((route.action === 'targetPrinter' || route.action === 'targetAms') && sameId(route.printerId, st.printerId)) {
        st.amsId = route.amsId ?? null;
        st.slot = null;
        renderSheet();
        return true;
      }
      return false;
    },
  };
  showSheet(ctrl);
}

/* ------------------------------------------------------------------ */
/* Location sheet: spools in this bin + place a spool here             */
/* ------------------------------------------------------------------ */

function openLocationSheet(locationId) {
  if (!find.location(locationId)) {
    toast('Unknown bin — refreshing', 'warn');
    refreshSoon();
    return;
  }
  const st = { busy: false };
  let lastKnown = find.location(locationId);
  const getLoc = () => (lastKnown = find.location(locationId) || lastKnown);
  const picker = spoolPicker({
    actionText: 'Place here',
    exclude: (s) => spoolsIn(getLoc()).some((x) => sameId(x.id, s.id)),
    onPick: (spool) => place(spool.id, spool),
  });

  async function place(spoolId, spool) {
    if (st.busy) return;
    const loc = getLoc();
    const pl = placement(find.spool(spoolId));
    if (pl?.type === 'location' && sameId(pl.location.id, loc.id)) {
      toast(`Already in ${str(loc.name, 'this bin')}`, 'info');
      return;
    }
    st.busy = true;
    picker.setBusy(true);
    renderSheet();
    try {
      await api('/api/assign', { method: 'POST', body: { spoolId, locationId: loc.id } });
      toast(`${spoolTitle(spool || find.spool(spoolId))} → ${str(loc.name, 'bin')}`, 'ok');
      refreshSoon();
    } catch (err) {
      toast(`Could not place spool: ${err.message}`, 'err');
    } finally {
      st.busy = false;
      picker.setBusy(false);
      if (current === ctrl) renderSheet();
    }
  }

  const ctrl = {
    title: () => str(getLoc().name, 'Bin'),
    scanKey: () => `loc:${locationId}`,
    mode: 'selectSpool',
    inWizard: false,
    live: true,
    dismissible: true,
    get busy() { return st.busy; },
    body() {
      const loc = getLoc();
      const here = spoolsIn(loc);
      return h('div', { class: 'dest' },
        h('div', { class: 'dest-col' },
          h('h3', { class: 'label section-title', text: `Place a spool in ${str(loc.name, 'this bin')}` }),
          scanHint(st.busy ? 'Saving…' : 'Scan a spool label, or pick one below.'),
          picker.el()),
        h('div', { class: 'dest-col' },
          h('h3', { class: 'label section-title', text: `In this bin (${here.length})` }),
          here.length
            ? h('ul', { class: 'picker-list', style: 'margin-top:0' }, here.map((spool) => h('li', { class: 'row' },
              h('button', { type: 'button', class: 'row-main', 'data-key': `here::${spool.id}`, onclick: () => openSpoolSheet(spool.id) },
                spoolRowContent(spool)))))
            : h('p', { class: 'no-ams', text: 'Nothing stored here yet.' })));
    },
    foot() {
      const loc = getLoc();
      return [
        h('span', { class: 'foot-note', text: 'Label worn or missing?' }),
        h('span', { class: 'spacer' }),
        labelButton('location', loc.id, str(loc.name, 'bin')),
      ];
    },
    onRoute(route) {
      if (route.action === 'selectSpool') {
        place(route.spoolId, find.spool(route.spoolId));
        return true;
      }
      return false;
    },
  };
  showSheet(ctrl);
}

/* ------------------------------------------------------------------ */
/* Add-spool wizard                                                    */
/* ------------------------------------------------------------------ */

const PRESETS = [
  // PLA Basic / PLA Matte / PETG HF are Bambu Lab product lines; ABS and ASA are generic.
  { label: 'PLA Basic', brand: 'Bambu Lab', material: 'PLA', color: '#1f1f1f', colorName: 'Black', grams: 1000 },
  { label: 'PLA Basic', brand: 'Bambu Lab', material: 'PLA', color: '#f2f2ee', colorName: 'White', grams: 1000 },
  { label: 'PLA Matte', brand: 'Bambu Lab', material: 'PLA', color: '#8a8d91', colorName: 'Grey', grams: 1000 },
  { label: 'PETG HF', brand: 'Bambu Lab', material: 'PETG', color: '#1f1f1f', colorName: 'Black', grams: 1000 },
  { label: 'PETG HF', brand: 'Bambu Lab', material: 'PETG', color: '#e9dcc0', colorName: 'Natural', grams: 1000 },
  { label: 'ABS', material: 'ABS', color: '#f2f2ee', colorName: 'White', grams: 1000 },
  { label: 'ASA', material: 'ASA', color: '#1f1f1f', colorName: 'Black', grams: 1000 },
];

const MATERIALS = ['PLA', 'PETG', 'ABS', 'ASA', 'TPU', 'PA', 'PC', 'PVA', 'Other'];

const COLORS = [
  ['Black', '#1f1f1f'], ['White', '#f2f2ee'], ['Grey', '#8a8d91'], ['Red', '#d33a2c'],
  ['Orange', '#f07a1a'], ['Yellow', '#f3c623'], ['Green', '#2e9d55'], ['Blue', '#2563c9'],
  ['Purple', '#7a4bc2'], ['Pink', '#e27aa8'], ['Brown', '#7b5236'], ['Natural', '#e9dcc0'],
];

const GRAM_CHOICES = [250, 500, 750, 1000];
const STEP_LABELS = ['Filament', 'Details', 'Label', 'Place'];

function openWizard() {
  const w = {
    step: 0, // 0 preset, 1 details, 2 label, 3 place, 4 done
    presetIndex: null,
    presetLabel: '',
    material: 'PLA',
    color: '#1f1f1f',
    colorName: 'Black',
    name: '',
    nameEdited: false,
    grams: 1000,
    brand: '', // chosen brand chip ('' = none)
    brandOther: false, // "Other" chip active: brandText is the brand
    brandText: '',
    errors: {},
    created: null, // { id, name, material, color, brand }
    creating: false,
    createError: null,
    createLocked: false, // outcome unknown: never resend from this wizard
    label: 'idle', // idle | printing | ok | error | skipped
    labelError: '',
    labelUncertain: false,
    placedAt: '',
  };

  const brandChoices = () => [...brandOptions(state.data?.spools, { extra: [loadLastBrand()] }), OTHER_BRAND];
  const currentBrand = () => validBrand(w.brandOther ? w.brandText : w.brand);
  /** Preselect `brand`: its chip when listed, else "Other" with the text filled in. */
  function selectBrand(brand) {
    const b = validBrand(brand);
    const hit = matchBrand(brandChoices(), b);
    Object.assign(w, hit ? { brand: hit, brandOther: false, brandText: '' } : { brand: '', brandOther: !!b, brandText: b });
  }
  selectBrand(loadLastBrand());

  const autoName = () => `${w.presetLabel && w.material === PRESETS[w.presetIndex]?.material ? w.presetLabel : w.material} ${w.colorName}`.trim();
  const refreshName = () => { if (!w.nameEdited) w.name = autoName(); };

  const getSpool = () => find.spool(w.created?.id) || w.created;
  /** Summary spool with the brand the wizard sent, until the inventory reports one. */
  const summarySpool = () => {
    const s = getSpool();
    return s && !validBrand(s.brand) && w.created?.brand ? { ...s, brand: w.created.brand } : s;
  };
  const dest = destinationPicker({
    getSpool,
    onDone: (desc) => {
      w.placedAt = desc;
      go(4);
    },
  });

  function go(step) {
    w.step = step;
    sheetBody.scrollTop = 0;
    renderSheet();
    sheetTitle.focus({ preventScroll: true });
  }

  function choosePreset(index) {
    if (index == null) {
      w.presetIndex = null;
      w.presetLabel = '';
    } else {
      const p = PRESETS[index];
      Object.assign(w, { presetIndex: index, presetLabel: p.label, material: p.material, color: p.color, colorName: p.colorName, grams: p.grams });
    }
    selectBrand((index != null && PRESETS[index].brand) || loadLastBrand());
    w.nameEdited = false;
    refreshName();
    go(1);
  }

  function validate() {
    const errors = {};
    const name = w.name.trim();
    if (!name) errors.name = 'Give the spool a name.';
    else if (name.length > 60) errors.name = 'Keep the name to 60 characters or fewer.';
    const g = Number(w.grams);
    if (!Number.isFinite(g) || !Number.isInteger(g) || g < 1 || g > 5000) errors.grams = 'Enter a whole number of grams between 1 and 5000.';
    if (!cssColor(w.color)) errors.color = 'Pick a colour.';
    if (w.brandOther) {
      const raw = w.brandText.trim();
      if (raw.length > BRAND_MAX) errors.brand = `Keep the brand to ${BRAND_MAX} characters or fewer.`;
      else if (raw && !validBrand(raw)) errors.brand = 'Type the brand name.';
    }
    w.errors = errors;
    return !Object.keys(errors).length;
  }

  async function create() {
    if (w.created || w.creating || w.createLocked) return; // create exactly once
    if (!validate()) {
      renderSheet();
      return;
    }
    w.creating = true;
    w.createError = null;
    renderSheet();
    const payload = { name: w.name.trim(), material: w.material, color: cssColor(w.color), weight: Number(w.grams) };
    const brand = currentBrand();
    if (brand) payload.brand = brand;
    const colorName = paletteColorName(COLORS, w.colorName, w.color);
    if (colorName) payload.colorName = colorName;
    // one key per attempt, made before the request so a transport resend reuses it
    const idempotencyKey = newRequestKey();
    try {
      const res = await api('/api/spools', { method: 'POST', body: payload, idempotencyKey });
      if (!res || typeof res !== 'object' || res.id == null || res.id === '') {
        throw new ApiError('The server did not confirm the new spool', 0, { ambiguous: true });
      }
      w.created = { id: res.id, name: payload.name, material: payload.material, color: payload.color, brand: payload.brand };
      saveLastBrand(payload.brand);
      w.creating = false;
      refreshSoon();
      go(2);
      startLabel();
    } catch (err) {
      w.creating = false;
      if (isValidationReject(err)) {
        w.createError = err.message; // definitely rejected: fixing the input and retrying is safe
      } else {
        // Lost response, timeout, 5xx, unreadable body, or any other refusal: the spool may
        // exist, or retrying will not help. No resend from here, automatic or manual.
        w.createLocked = true;
        w.createError = `${err.message}. The spool may already exist.`;
        refreshSoon();
      }
      renderSheet();
    }
  }

  async function startLabel() {
    if (!w.created || w.label === 'printing') return;
    w.label = 'printing';
    w.labelError = '';
    w.labelUncertain = false;
    if (current === ctrl) renderSheet();
    try {
      await sendLabel('spool', w.created.id);
      w.label = 'ok';
    } catch (err) {
      w.label = 'error';
      w.labelError = err.message;
      w.labelUncertain = labelUncertain(err);
    }
    if (current === ctrl) renderSheet();
  }

  function reset() {
    Object.assign(w, {
      step: 0, presetIndex: null, presetLabel: '', material: 'PLA', color: '#1f1f1f', colorName: 'Black',
      name: '', nameEdited: false, grams: 1000, brand: '', brandOther: false, brandText: '', errors: {}, created: null, creating: false, createError: null, createLocked: false,
      label: 'idle', labelError: '', labelUncertain: false, placedAt: '',
    });
    selectBrand(loadLastBrand());
    go(0);
  }

  const footSummary = () => [currentBrand(), w.material, w.colorName, `${w.grams || '?'} g`].filter(Boolean).join(' · ');

  /* ---- step bodies ---- */

  function presetBody() {
    return [
      h('h3', { class: 'label section-title', text: 'Start from a common filament' }),
      h('div', { class: 'presets' },
        PRESETS.map((p, i) => h('button', {
          type: 'button', class: 'preset', 'data-key': `preset::${i}`, 'aria-pressed': w.presetIndex === i ? 'true' : 'false',
          'aria-label': `${p.label} ${p.colorName}, ${p.grams} grams`,
          onclick: () => choosePreset(i),
        },
        swatch(p.color),
        h('span', { class: 'preset-mat', text: p.material }),
        h('span', { class: 'preset-name', text: `${p.label} ${p.colorName}` }),
        h('span', { class: 'preset-meta', text: `${p.grams} g` }))),
        h('button', { type: 'button', class: 'preset is-custom', 'data-key': 'preset::custom', onclick: () => choosePreset(null) },
          h('span', { class: 'preset-mat', text: 'Custom' }),
          h('span', { class: 'preset-name', text: 'Set everything yourself' }),
          h('span', { class: 'preset-meta', text: 'Any material' }))),
    ];
  }

  function detailsBody() {
    const locked = w.creating || w.createLocked;
    const setMaterial = (m) => {
      w.material = m;
      refreshName();
      renderSheet();
    };
    const setColor = (name, hex) => {
      w.color = hex;
      w.colorName = name;
      refreshName();
      renderSheet();
    };
    const isPalette = COLORS.some(([, hex]) => hex === w.color);
    const colorInput = h('input', {
      type: 'color', value: cssColor(w.color) || '#1f1f1f', 'aria-label': 'Custom colour', disabled: locked,
      'data-key': 'color-custom',
    });
    colorInput.addEventListener('change', () => setColor(colorInput.value.toUpperCase(), colorInput.value));

    const nameInput = h('input', {
      type: 'text', value: w.name, maxlength: 60, autocomplete: 'off', spellcheck: 'false', id: 'wiz-name',
      'data-key': 'wiz-name', 'aria-invalid': w.errors.name ? 'true' : null, 'aria-describedby': 'wiz-name-err', disabled: locked,
    });
    nameInput.addEventListener('input', () => {
      w.name = nameInput.value;
      w.nameEdited = true;
    });
    nameInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        create();
      }
    });

    const gramsInput = h('input', {
      type: 'number', inputmode: 'numeric', min: 1, max: 5000, step: 1, value: String(w.grams), id: 'wiz-grams',
      'data-key': 'wiz-grams', 'aria-invalid': w.errors.grams ? 'true' : null, 'aria-describedby': 'wiz-grams-err', disabled: locked,
    });
    gramsInput.addEventListener('input', () => {
      w.grams = gramsInput.value === '' ? '' : Number(gramsInput.value);
      for (const chip of sheetBody.querySelectorAll('.chip-btn')) chip.setAttribute('aria-pressed', String(Number(chip.dataset.g) === w.grams));
    });
    gramsInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        create();
      }
    });
    const bump = (d) => {
      const g = Number(w.grams) || 0;
      w.grams = Math.max(1, Math.min(5000, Math.round(g + d)));
      renderSheet();
    };

    // Brand: tap a chip to choose it, tap it again for no brand; "Other" opens a text field.
    const setBrand = (b) => {
      if (b === OTHER_BRAND) {
        w.brandOther = !w.brandOther;
        w.brand = '';
      } else {
        w.brand = w.brand === b && !w.brandOther ? '' : b;
        w.brandOther = false;
      }
      delete w.errors.brand;
      renderSheet();
      if (w.brandOther) sheetBody.querySelector('[data-key="wiz-brand"]')?.focus({ preventScroll: true });
    };
    const brandInput = w.brandOther ? h('input', {
      type: 'text', value: w.brandText, maxlength: BRAND_MAX, autocomplete: 'off', spellcheck: 'false', id: 'wiz-brand',
      class: 'brand-input', placeholder: 'Type the brand', 'aria-label': 'Brand name',
      'data-key': 'wiz-brand', 'aria-invalid': w.errors.brand ? 'true' : null, 'aria-describedby': w.errors.brand ? 'wiz-brand-err' : null,
      disabled: locked,
    }) : null;
    if (brandInput) {
      brandInput.addEventListener('input', () => {
        w.brandText = brandInput.value;
        const note = sheetFoot.querySelector('[data-role="wiz-summary"]');
        if (note) note.textContent = footSummary();
      });
      brandInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          create();
        }
      });
    }
    const brandSection = h('div', { class: 'section brand-section' },
      h('h3', { class: 'label section-title', id: 'brand-h', text: 'Brand · optional' }),
      h('div', { class: 'chips brand-chips', role: 'group', 'aria-labelledby': 'brand-h' },
        brandChoices().map((b) => {
          const pressed = b === OTHER_BRAND ? w.brandOther : !w.brandOther && w.brand === b;
          return h('button', {
            type: 'button', class: `chip-btn brand-chip${b === OTHER_BRAND ? ' is-other' : ''}`, 'aria-pressed': pressed ? 'true' : 'false',
            'data-key': `brand::${b}`, disabled: locked, text: b, onclick: () => setBrand(b),
          });
        }),
        brandInput),
      w.errors.brand ? h('span', { class: 'field-error', id: 'wiz-brand-err', role: 'alert', text: w.errors.brand }) : null);

    return h('div', { class: 'form-grid' },
      brandSection,
      h('div', {},
        h('div', { class: 'section' },
          h('h3', { class: 'label section-title', id: 'mat-h', text: 'Material' }),
          h('div', { class: 'seg', role: 'group', 'aria-labelledby': 'mat-h' }, MATERIALS.map((m) => h('button', {
            type: 'button', class: 'seg-btn', 'aria-pressed': w.material === m ? 'true' : 'false', 'data-key': `mat::${m}`,
            disabled: locked, text: m, onclick: () => setMaterial(m),
          })))),
        h('div', { class: 'section' },
          h('h3', { class: 'label section-title', id: 'col-h', text: `Colour · ${w.colorName}` }),
          h('div', { class: 'colors', role: 'group', 'aria-labelledby': 'col-h' },
            COLORS.map(([name, hex]) => h('button', {
              type: 'button', class: 'color-btn', 'aria-pressed': w.color === hex ? 'true' : 'false', 'aria-label': name,
              'data-key': `col::${name}`, disabled: locked, onclick: () => setColor(name, hex),
            }, swatch(hex))),
            h('label', { class: `color-custom${isPalette ? '' : ' is-active'}` }, colorInput, h('span', { text: 'Custom' }))),
          w.errors.color ? h('p', { class: 'field-error', text: w.errors.color }) : null)),
      h('div', {},
        h('div', { class: 'section field' },
          h('label', { class: 'label', for: 'wiz-name', text: 'Spool name' }),
          nameInput,
          h('span', { class: 'field-error', id: 'wiz-name-err', role: w.errors.name ? 'alert' : null, text: w.errors.name || '' })),
        h('div', { class: 'section field' },
          h('label', { class: 'label', for: 'wiz-grams', text: 'Filament weight (g)' }),
          h('div', { class: 'grams' },
            h('button', { type: 'button', class: 'btn', 'aria-label': 'Minus 50 grams', disabled: locked, onclick: () => bump(-50), text: '−' }),
            gramsInput,
            h('button', { type: 'button', class: 'btn', 'aria-label': 'Plus 50 grams', disabled: locked, onclick: () => bump(50), text: '+' })),
          h('div', { class: 'chips' }, GRAM_CHOICES.map((g) => h('button', {
            type: 'button', class: 'chip-btn', 'data-g': g, 'aria-pressed': Number(w.grams) === g ? 'true' : 'false',
            disabled: locked, text: `${g} g`, onclick: () => { w.grams = g; renderSheet(); },
          }))),
          h('span', { class: 'field-error', id: 'wiz-grams-err', role: w.errors.grams ? 'alert' : null, text: w.errors.grams || '' })),
        w.createError
          ? h('div', { class: 'status-block is-error', role: 'alert' },
            h('span', { class: 'status-icon', 'aria-hidden': 'true', text: '!' }),
            h('div', { class: 'status-text' },
              h('h3', { text: w.createLocked ? 'Check inventory before creating again' : 'Spool not created' }),
              h('p', { text: w.createError })))
          : null));
  }

  function labelBody() {
    let block;
    if (w.label === 'printing' || w.label === 'idle') {
      block = h('div', { class: 'status-block', role: 'status' },
        h('div', { class: 'spinner', 'aria-hidden': 'true' }),
        h('div', { class: 'status-text' }, h('h3', { text: 'Sending label…' }), h('p', { text: 'This can take up to a minute. Stick the label on the spool once it comes out.' })));
    } else if (w.label === 'ok') {
      block = h('div', { class: 'status-block is-ok', role: 'status' },
        h('span', { class: 'status-icon', 'aria-hidden': 'true', text: '✓' }),
        h('div', { class: 'status-text' }, h('h3', { text: 'Label sent' }), h('p', { text: 'Stick it on the spool once it comes out, then choose where it goes.' })));
    } else {
      block = h('div', { class: 'status-block is-error', role: 'alert' },
        h('span', { class: 'status-icon', 'aria-hidden': 'true', text: '!' }),
        h('div', { class: 'status-text' },
          h('h3', { text: w.labelUncertain ? CHECK_PRINTER : 'Label not printed' }),
          h('p', { text: w.labelUncertain
            ? `${w.labelError}. The label may still have printed. The spool is saved — retry only if nothing came out, or skip and reprint later from Inventory.`
            : `${w.labelError}. The spool is saved — retry, or skip and reprint later from Inventory.` })));
    }
    return [spoolSummary(summarySpool()), block];
  }

  function doneBody() {
    return [
      spoolSummary(summarySpool()),
      h('div', { class: 'status-block is-ok', role: 'status' },
        h('span', { class: 'status-icon', 'aria-hidden': 'true', text: '✓' }),
        h('div', { class: 'status-text' },
          h('h3', { text: w.placedAt ? 'Spool added and placed' : 'Spool added' }),
          h('p', { text: w.placedAt ? `Now in ${w.placedAt}.` : 'Not placed yet — scan its label any time to load or store it.' }),
          w.label === 'skipped' || w.label === 'error' ? h('p', { text: 'No label printed — reprint it from Inventory.' }) : null)),
    ];
  }

  const ctrl = {
    title: () => (w.step === 4 ? 'Spool added' : 'Add spool'),
    steps: () => ({ labels: STEP_LABELS, index: Math.min(w.step, 4) }),
    scanKey: () => `wizard:${w.step}:${w.created?.id ?? ''}`,
    get mode() { return w.step === 3 ? 'destination' : w.step === 4 ? 'idle' : 'wizard'; },
    inWizard: true,
    get live() { return w.step >= 3; },
    dismissible: false,
    get busy() { return w.creating || dest.busy; },
    body() {
      if (w.step === 0) return presetBody();
      if (w.step === 1) return detailsBody();
      if (w.step === 2) return labelBody();
      if (w.step === 3) return [spoolSummary(summarySpool()), h('div', { style: 'height:12px' }), dest.body()];
      return doneBody();
    },
    foot() {
      if (w.step === 0) {
        return [h('span', { class: 'foot-note', text: 'Pick a preset — you can adjust everything next.' }), h('span', { class: 'spacer' }),
          h('button', { type: 'button', class: 'btn btn-ghost', text: 'Cancel', onclick: () => closeSheet() })];
      }
      if (w.step === 1 && w.createLocked) {
        return [h('span', { class: 'foot-note', text: 'Check inventory before creating again.' }), h('span', { class: 'spacer' }),
          h('button', { type: 'button', class: 'btn btn-primary', text: 'Go to inventory', onclick: () => {
            closeSheet({ force: true });
            setView('inventory');
            refreshSoon();
          } })];
      }
      if (w.step === 1) {
        const btn = h('button', {
          type: 'button', class: `btn btn-primary${w.creating ? ' is-busy' : ''}`, disabled: w.creating, 'aria-busy': w.creating ? 'true' : 'false',
          text: w.createError ? 'Try again' : 'Create spool', onclick: () => create(),
        });
        return [h('button', { type: 'button', class: 'btn btn-ghost', text: 'Back', disabled: w.creating, onclick: () => go(0) }),
          h('span', { class: 'spacer' }),
          h('span', { class: 'foot-note', 'data-role': 'wiz-summary', text: footSummary() }),
          btn];
      }
      if (w.step === 2) {
        if (w.label === 'error') {
          return [h('span', { class: 'spacer' }),
            h('button', { type: 'button', class: 'btn', text: 'Skip label', onclick: () => { w.label = 'skipped'; go(3); } }),
            h('button', { type: 'button', class: 'btn btn-primary', text: 'Retry print', onclick: () => startLabel() })];
        }
        if (w.label === 'ok') {
          return [h('button', { type: 'button', class: 'btn btn-ghost', text: 'Print again', onclick: () => startLabel() }),
            h('span', { class: 'spacer' }),
            h('button', { type: 'button', class: 'btn btn-primary', text: 'Choose destination', onclick: () => go(3) })];
        }
        return [h('span', { class: 'spacer' }),
          h('button', { type: 'button', class: 'btn', text: 'Skip label', onclick: () => { w.label = 'skipped'; go(3); } }),
          h('button', { type: 'button', class: 'btn btn-primary is-busy', disabled: true, 'aria-busy': 'true', text: 'Printing' })];
      }
      if (w.step === 3) {
        return [h('span', { class: 'foot-note', text: 'Not sure yet? You can place it later by scanning its label.' }), h('span', { class: 'spacer' }),
          h('button', { type: 'button', class: 'btn', disabled: dest.busy, text: 'Place later', onclick: () => { w.placedAt = ''; go(4); } })];
      }
      return [h('button', { type: 'button', class: 'btn', text: 'Add another', onclick: () => reset() }), h('span', { class: 'spacer' }),
        h('button', { type: 'button', class: 'btn btn-primary', text: 'Done', onclick: () => closeSheet() })];
    },
    onRoute(route) {
      if (w.step === 3) return dest.onRoute(route);
      return false;
    },
  };
  showSheet(ctrl);
}

/* ------------------------------------------------------------------ */
/* Settings: theme + system actions                                    */
/* ------------------------------------------------------------------ */

const SVG_NS = 'http://www.w3.org/2000/svg';
const ICONS = {
  power: [['path', { d: 'M12 3v8' }], ['path', { d: 'M6.34 6.34a8 8 0 1 0 11.32 0' }]],
  reboot: [['path', { d: 'M20 12a8 8 0 1 1-8-8c2.2 0 4.3 0.9 5.9 2.4L20 8' }], ['path', { d: 'M20 3v5h-5' }]],
  exit: [
    ['rect', { x: '3', y: '4', width: '18', height: '16', rx: '2' }],
    ['path', { d: 'M3 8.5h18' }],
    ['path', { d: 'M9.5 11.5l5 5M14.5 11.5l-5 5' }],
  ],
  restart: [
    ['path', { d: 'M4 12a8 8 0 0 1 14-5.3L20 8' }],
    ['path', { d: 'M20 3v5h-5' }],
    ['path', { d: 'M20 12a8 8 0 0 1-14 5.3L4 16' }],
    ['path', { d: 'M4 21v-5h5' }],
  ],
};

/** Inline stroke icon from the static ICONS table (no markup parsing). */
function svgIcon(name) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('class', 'icon');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('focusable', 'false');
  for (const [tag, attrs] of ICONS[name] || []) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    svg.append(node);
  }
  return svg;
}

function openSettings() {
  const gate = confirmGate();
  // avail: 'loading' | 'yes' | 'no' | 'error'
  const st = { avail: 'loading', error: '', timer: 0, sleepMinutes: null };

  async function loadAvailability() {
    try {
      const res = await api('/api/system');
      st.avail = res && res.actions === true ? 'yes' : 'no';
      st.sleepMinutes = res && res.display === true ? idleMsFrom(res.displayIdleMinutes) / 60000 : null;
    } catch {
      st.avail = 'error';
    }
    if (current === ctrl) renderSheet();
  }

  function rerenderLater() {
    clearTimeout(st.timer);
    const wait = gate.remaining(Date.now());
    if (wait > 0) st.timer = setTimeout(() => { if (current === ctrl) renderSheet(); }, wait + 30);
  }

  function tap(action) {
    if (st.avail !== 'yes') return;
    const result = gate.tap(action.id, Date.now());
    if (result === 'busy') return;
    st.error = '';
    if (result === 'send') send(action);
    else {
      rerenderLater();
      renderSheet();
    }
  }

  async function send(action) {
    clearTimeout(st.timer);
    renderSheet();
    try {
      await api(`/api/system/${encodeURIComponent(action.id)}`, { method: 'POST', body: {} });
    } catch (err) {
      gate.done();
      st.error = `${action.label} failed: ${err.message}`;
      if (current === ctrl) renderSheet();
      return;
    }
    gate.done();
    closeSheet({ force: true });
    showSystemOverlay(action);
  }

  function message() {
    if (st.error) return st.error;
    if (st.avail === 'loading') return 'Checking power controls...';
    if (st.avail === 'no') return 'Power controls are only available on the kiosk itself';
    if (st.avail === 'error') return 'Power controls are unavailable right now';
    return 'Tap a button twice to confirm.';
  }

  const ctrl = {
    title: () => 'Settings',
    mode: 'idle',
    inWizard: false,
    live: false,
    compact: true,
    settings: true,
    dismissible: true,
    get busy() { return !!gate.busy; },
    body() {
      const select = h('select', {
        class: 'select',
        id: 'theme-select',
        'data-key': 'theme',
        onchange: (e) => applyTheme(e.target.value),
      }, THEMES.map((t) => h('option', { value: t.id, text: t.label })));
      select.value = currentTheme();
      const n = st.sleepMinutes;
      return [
        h('div', { class: 'settings-field' },
          h('label', { class: 'label', for: 'theme-select', text: 'Theme' }),
          h('span', { class: 'select-wrap' }, select),
          h('p', { class: 'settings-hint', text: 'Applies right away and is remembered on this screen.' })),
        n == null ? null : h('div', { class: 'settings-field' },
          h('span', { class: 'label', text: 'Screen' }),
          h('p', { class: 'settings-hint', 'data-role': 'screen-sleep', text: `Screen sleeps after ${n} min of inactivity when no print is running` })),
      ];
    },
    foot() {
      const now = Date.now();
      const armed = gate.armedAt(now);
      const busyId = gate.busy;
      const enabled = st.avail === 'yes';
      return h('div', { class: 'sys-foot' },
        h('p', { class: `sys-msg${st.error ? ' is-error' : ''}`, role: st.error ? 'alert' : 'status', text: message() }),
        h('div', { class: 'sys-actions', role: 'group', 'aria-label': 'Power' },
          SYSTEM_ACTIONS.map((a) => {
            const isArmed = armed === a.id;
            const isBusy = busyId === a.id;
            const cls = ['sys-btn', a.danger && 'is-danger', isArmed && 'is-armed', isBusy && 'is-busy'].filter(Boolean).join(' ');
            return h('button', {
              type: 'button',
              class: cls,
              'data-key': `sys:${a.id}`,
              'data-action': a.id,
              disabled: !enabled || !!busyId,
              'aria-busy': isBusy ? 'true' : null,
              onclick: () => tap(a),
            },
            svgIcon(a.icon),
            h('span', { class: 'sys-label', text: isBusy ? 'Sending...' : isArmed ? 'Tap again to confirm' : a.label }));
          })));
    },
    onClose() {
      clearTimeout(st.timer);
    },
  };
  showSheet(ctrl);
  loadAvailability();
}

let sysOverlayEl = null;

function showSystemOverlay(action) {
  if (sysOverlayEl) sysOverlayEl.remove();
  const title = h('h2', { id: 'sys-overlay-title', tabindex: '-1', text: action.overlay.title });
  const el = h('div', {
    class: 'sys-overlay',
    role: 'alertdialog',
    'aria-modal': 'true',
    'aria-labelledby': 'sys-overlay-title',
  },
  h('div', { class: 'spinner', 'aria-hidden': 'true' }),
  title,
  action.overlay.text ? h('p', { text: action.overlay.text }) : null);
  sysOverlayEl = el;
  document.body.append(el);
  appEl.inert = true;
  title.focus({ preventScroll: true });
  if (action.waitForHealth) watchRestart(el);
}

async function probeHealth() {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 2500);
  try {
    const res = await fetch('/health', { cache: 'no-store', signal: ctrl.signal, credentials: 'same-origin' });
    if (!res.ok) return false;
    const body = await res.json().catch(() => null);
    return !!(body && body.ok);
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

async function watchRestart(el) {
  const watch = healthWatch({ start: Date.now() });
  for (;;) {
    const verdict = watch.feed(await probeHealth(), Date.now());
    if (verdict === 'reload') {
      window.location.reload();
      return;
    }
    if (verdict === 'timeout') break;
    await new Promise((resolve) => setTimeout(resolve, HEALTH_INTERVAL_MS));
  }
  el.classList.add('is-error');
  const title = h('h2', { id: 'sys-overlay-title', tabindex: '-1', text: 'The kiosk did not come back' });
  el.replaceChildren(
    title,
    h('p', { text: 'No answer after 60 seconds. Try reloading; if that fails, restart the Pi.' }),
    h('button', { type: 'button', class: 'btn btn-primary', text: 'Reload', onclick: () => window.location.reload() }));
  title.focus({ preventScroll: true });
}

/* ------------------------------------------------------------------ */
/* Screen sleep / wake                                                 */
/* ------------------------------------------------------------------ */

// Only when /api/system says this browser drives the physical screen (the kiosk
// itself). Policy lives in display.js; this wires events, polls and the tab switch.
let display = null;
const DISPLAY_INIT_RETRY_MS = 30000;
const WAKE_RELEASE_MS = 600; // a wake gesture ends this long after the release...
const WAKE_STUCK_MS = 5000; // ...or is abandoned if no release ever arrives

function sendDisplay(target) {
  return api(`/api/display/${target}`, { method: 'POST', body: {}, timeout: 5000 });
}

async function initDisplay() {
  let res;
  try {
    res = await api('/api/system');
  } catch {
    setTimeout(initDisplay, DISPLAY_INIT_RETRY_MS);
    return;
  }
  if (!res || res.display !== true || display) return;
  display = createDisplayController({
    idleMs: idleMsFrom(res.displayIdleMinutes),
    now: () => performance.now(),
    send: sendDisplay,
    canSleep: () => !sysOverlayEl,
  });
  display.activity(); // a screen left dark by a previous run comes back
  if (state.data && !state.error) display.observe(state.data.printers); // baseline
  setInterval(() => display.tick(), DISPLAY_TICK_MS);
}

function observeDisplay(printers) {
  if (!display) return;
  const { starts } = display.observe(printers);
  // a new print: show it (an open sheet stays as it is, on top)
  if (starts.length && state.view !== 'machines') setView('machines');
}

// The touch that wakes a dark screen must not also press whatever is under it:
// swallow that one gesture, from the press to its click (or shortly after release).
const wake = { active: false, since: 0, timer: 0 };

function swallow(e) {
  e.preventDefault();
  e.stopImmediatePropagation();
}

function endWake() {
  clearTimeout(wake.timer);
  wake.active = false;
}

function onWakePress(e) {
  if (wake.active) {
    if (performance.now() - wake.since < WAKE_STUCK_MS) {
      swallow(e);
      return;
    }
    endWake();
  }
  if (!display) return;
  if (display.asleep) {
    wake.active = true;
    wake.since = performance.now();
    clearTimeout(wake.timer);
    swallow(e);
  }
  display.activity();
}

function onWakeRelease(e) {
  if (!wake.active) return;
  swallow(e);
  clearTimeout(wake.timer);
  wake.timer = setTimeout(endWake, WAKE_RELEASE_MS);
}

function onWakeClick(e) {
  if (!wake.active) return;
  swallow(e);
  endWake();
}

const WAKE_OPTS = { capture: true, passive: false };
for (const type of ['pointerdown', 'mousedown', 'touchstart']) window.addEventListener(type, onWakePress, WAKE_OPTS);
for (const type of ['pointerup', 'mouseup', 'touchend', 'pointercancel', 'touchcancel']) window.addEventListener(type, onWakeRelease, WAKE_OPTS);
window.addEventListener('click', onWakeClick, WAKE_OPTS);
// keys and wheel wake the screen but are still handled normally (a scan still routes)
window.addEventListener('keydown', () => display?.activity(), true);
window.addEventListener('wheel', () => display?.activity(), { capture: true, passive: true });

/* ------------------------------------------------------------------ */
/* Scanner                                                             */
/* ------------------------------------------------------------------ */

let scanChain = Promise.resolve();

/** Patterns typical of setup / provisioning QR codes that carry credentials. */
const SECRET_HINTS = /(^WIFI:)|(^[a-z][a-z0-9+.-]*:\/\/[^/\s]*@)|(pass(word)?|pwd|secret|token|api[_-]?key|access[_-]?code|auth|bearer|credential|private)/i;

/** Suffix naming a scanned code on screen; empty for anything that looks like a secret. */
function describeCode(code) {
  const c = String(code);
  const opaqueBlob = c.length >= 24 && /^[A-Za-z0-9+/=_-]+$/.test(c) && /\d/.test(c) && /[A-Za-z]/.test(c);
  if (SECRET_HINTS.test(c) || opaqueBlob || /[{}]/.test(c)) return '';
  return ` “${c.length > 40 ? `${c.slice(0, 37)}…` : c}”`;
}

attachScanner(window, (code, ctx) => {
  display?.activity();
  if (sysOverlayEl) return; // shutting down / restarting: nothing to route to
  flash();
  if (current?.busy) {
    toast('Hold on — still saving the last change', 'warn');
    return;
  }
  // capture the originating workflow before anything is queued or awaited
  const origin = scanContext();
  scanChain = scanChain.then(() => handleScan(code, ctx, origin)).catch(() => {});
});

function discardStale() {
  toast('Scan ignored — the screen changed before it was looked up. Scan again.', 'warn');
}

async function handleScan(code, { undo }, origin) {
  if (scanContext() !== origin) return discardStale();
  let result;
  try {
    // POST keeps scanned payloads (which may be setup secrets) out of URLs and access logs
    result = await api('/api/scan', { method: 'POST', body: { code } });
  } catch (err) {
    if (scanContext() !== origin) return discardStale();
    if (err.status === 404) {
      undo();
      toast(`Unknown label${describeCode(code)}`, 'warn');
    } else {
      toast(`Scan lookup failed: ${err.message}`, 'err', {
        action: {
          label: 'Retry',
          // a retry belongs to the same workflow; it is dropped if that has moved on
          run: () => {
            scanChain = scanChain.then(() => handleScan(code, { undo: () => {} }, origin)).catch(() => {});
          },
        },
      });
    }
    return;
  }
  if (scanContext() !== origin) return discardStale();
  if (!result || typeof result !== 'object' || !result.kind) {
    undo();
    toast(`Unknown label${describeCode(code)}`, 'warn');
    return;
  }
  if (current?.busy) {
    toast('Hold on — still saving the last change', 'warn');
    return;
  }
  const mode = current ? current.mode : 'idle';
  const route = routeScan(result, mode, { inWizard: !!current?.inWizard });
  if (current?.onRoute && current.onRoute(route, result)) return;

  switch (route.action) {
    case 'openSpool':
    case 'selectSpool':
      if (current?.inWizard && current.mode !== 'idle') {
        toast('Finish adding the new spool first', 'warn');
        return;
      }
      openSpoolSheet(route.spoolId);
      return;
    case 'targetPrinter':
    case 'pickPrinter':
      if (!find.printer(route.printerId)) return toast('That printer is not connected to this kiosk', 'warn');
      openTargetSheet({ printerId: route.printerId });
      return;
    case 'targetAms':
    case 'pickAms': {
      const hit = find.ams(route.printerId, route.amsId);
      if (!hit) return toast('That AMS is not connected to this kiosk', 'warn');
      openTargetSheet({ printerId: hit.printer.id, amsId: hit.ams.id });
      return;
    }
    case 'targetLocation':
    case 'placeAt':
      openLocationSheet(route.locationId);
      return;
    case 'ignore':
      toast(route.reason || 'Scan ignored here', 'warn');
      return;
    default:
      toast(`Unrecognised label${describeCode(code)}`, 'warn');
  }
}

/* ------------------------------------------------------------------ */
/* Boot                                                                */
/* ------------------------------------------------------------------ */

renderMachines();
renderInventory();
renderLocations();
renderConn();
poll();
initDisplay();
