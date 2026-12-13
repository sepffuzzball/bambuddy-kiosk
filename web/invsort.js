// Inventory sorting - pure helpers, no DOM.
//
// A sort is { key, dir } with key one of SORT_KEYS and dir 'asc' | 'desc'.
// Callers supply accessors so this module never needs the kiosk's state:
//   title(spool)  -> display name (string)
//   place(spool)  -> displayed placement text, or null/'' when unplaced
// Tie-breaks are always ascending so equal rows keep a predictable order in
// either direction.

export const SORT_KEYS = Object.freeze(['name', 'location', 'id']);
export const SORT_DIRS = Object.freeze(['asc', 'desc']);
export const DEFAULT_SORT = Object.freeze({ key: 'name', dir: 'asc' });
export const SORT_STORAGE_KEY = 'bambuddy-kiosk.invSort';

const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });

/** Normalise anything (object or JSON string) into a valid sort, else the default. */
export function parseSort(raw) {
  let value = raw;
  if (typeof value === 'string') {
    try { value = JSON.parse(value); } catch { return { ...DEFAULT_SORT }; }
  }
  if (!value || typeof value !== 'object') return { ...DEFAULT_SORT };
  if (!SORT_KEYS.includes(value.key) || !SORT_DIRS.includes(value.dir)) return { ...DEFAULT_SORT };
  return { key: value.key, dir: value.dir };
}

/** Tapping a header: a new key sorts ascending, the active key flips direction. */
export function nextSort(current, key) {
  if (!SORT_KEYS.includes(key)) return parseSort(current);
  const cur = parseSort(current);
  if (cur.key === key) return { key, dir: cur.dir === 'asc' ? 'desc' : 'asc' };
  return { key, dir: 'asc' };
}

export function loadSort(storage = globalThis.localStorage) {
  try { return parseSort(storage?.getItem(SORT_STORAGE_KEY) ?? null); } catch { return { ...DEFAULT_SORT }; }
}

export function saveSort(sort, storage = globalThis.localStorage) {
  try { storage?.setItem(SORT_STORAGE_KEY, JSON.stringify(parseSort(sort))); } catch { /* storage full or blocked */ }
}

/** "#12" - the number printed on spool labels. */
export function spoolNumber(id) {
  return id == null || id === '' ? '' : `#${id}`;
}

/** Compare spool ids numerically when both are numbers, else naturally as text. */
export function compareIds(a, b) {
  const na = Number(a);
  const nb = Number(b);
  const fa = a !== null && a !== '' && Number.isFinite(na);
  const fb = b !== null && b !== '' && Number.isFinite(nb);
  if (fa && fb) return na - nb;
  if (fa !== fb) return fa ? -1 : 1;
  return collator.compare(String(a ?? ''), String(b ?? ''));
}

const text = (v) => (v == null ? '' : String(v));

/** Build a comparator for `sort` using the given accessors. */
export function makeComparator(sort, { title = (s) => text(s?.name), place = () => null } = {}) {
  const { key, dir } = parseSort(sort);
  const sign = dir === 'desc' ? -1 : 1;
  const byName = (a, b) => collator.compare(text(title(a)), text(title(b)));
  const byId = (a, b) => compareIds(a?.id, b?.id);
  return (a, b) => {
    if (key === 'id') return sign * byId(a, b) || byName(a, b);
    if (key === 'location') {
      const pa = text(place(a));
      const pb = text(place(b));
      if (!pa !== !pb) return pa ? -1 : 1; // unplaced last, whatever the direction
      return sign * collator.compare(pa, pb) || byName(a, b) || byId(a, b);
    }
    return sign * byName(a, b) || byId(a, b);
  };
}

/** Return a new array of spools sorted by `sort`. */
export function sortSpools(spools, sort, accessors) {
  return [...(spools || [])].sort(makeComparator(sort, accessors));
}
