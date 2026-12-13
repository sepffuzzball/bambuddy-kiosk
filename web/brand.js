// Spool brand helpers for the add-spool wizard - pure, no DOM.
//
// A brand is an optional trimmed string of 1..BRAND_MAX characters. The wizard
// offers brands already in the inventory first, then a fixed list of common
// brands, then "Other" (free text).

export const BRAND_MAX = 64;
export const OTHER_BRAND = 'Other';
export const COMMON_BRANDS = Object.freeze([
  'Bambu Lab', 'Polymaker', 'eSUN', 'Sunlu', 'Elegoo', 'Overture', 'Prusament',
]);
export const LAST_BRAND_KEY = 'bambuddy-kiosk.lastBrand';
/** Inventory brands shown as chips beyond this many fall back to "Other". */
export const MAX_INVENTORY_BRANDS = 6;

/** Trim (and collapse inner whitespace); '' when the value is not a usable string. */
export function cleanBrand(value) {
  if (typeof value !== 'string') return '';
  return value.replace(/\s+/g, ' ').trim();
}

/** A brand ready to send, or '' when it is empty or too long. */
export function validBrand(value) {
  const b = cleanBrand(value);
  return b && b.length <= BRAND_MAX && b.toLowerCase() !== OTHER_BRAND.toLowerCase() ? b : '';
}

const fold = (s) => s.toLocaleLowerCase();

/**
 * Chip options: brands found in `spools` (most used first, then alphabetical,
 * capped at `max`), then `extra` (e.g. the last brand used) when it is not
 * already listed, then COMMON_BRANDS, deduped case-insensitively (first spelling
 * wins). "Other" is not included; the caller always adds it last.
 */
export function brandOptions(spools, { extra = [], max = MAX_INVENTORY_BRANDS } = {}) {
  const counts = new Map(); // folded -> { name, n }
  for (const spool of Array.isArray(spools) ? spools : []) {
    const b = validBrand(spool?.brand);
    if (!b) continue;
    const k = fold(b);
    const entry = counts.get(k);
    if (entry) entry.n += 1;
    else counts.set(k, { name: b, n: 1 });
  }
  const inventory = [...counts.values()]
    .sort((a, b) => b.n - a.n || a.name.localeCompare(b.name, undefined, { sensitivity: 'base' }))
    .slice(0, Math.max(0, max))
    .map((e) => e.name);
  const out = [];
  const seen = new Set();
  for (const b of [...inventory, ...extra.map(validBrand), ...COMMON_BRANDS]) {
    if (!b || seen.has(fold(b))) continue;
    seen.add(fold(b));
    out.push(b);
  }
  return out;
}

/** The option matching `brand` case-insensitively, or null. */
export function matchBrand(options, brand) {
  const b = validBrand(brand);
  if (!b) return null;
  return options.find((o) => fold(o) === fold(b)) ?? null;
}

export function loadLastBrand(storage = globalThis.localStorage) {
  try {
    return validBrand(storage?.getItem(LAST_BRAND_KEY) ?? '');
  } catch {
    return '';
  }
}

/** Remember the brand of the last created spool; no brand forgets it. */
export function saveLastBrand(brand, storage = globalThis.localStorage) {
  try {
    const b = validBrand(brand);
    if (b) storage?.setItem(LAST_BRAND_KEY, b);
    else storage?.removeItem(LAST_BRAND_KEY);
  } catch {
    /* storage unavailable: nothing to remember */
  }
}

/**
 * The palette name for a colour, only when (name, hex) is an exact palette entry
 * (case-insensitive hex). Custom colours have no name and return ''.
 */
export function paletteColorName(palette, name, hex) {
  if (typeof name !== 'string' || typeof hex !== 'string') return '';
  const hit = palette.find(([n, x]) => n === name && x.toLowerCase() === hex.toLowerCase());
  return hit ? hit[0] : '';
}
