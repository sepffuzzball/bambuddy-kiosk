// Pure layout logic for AMS units, including the 3-high rack ("rack-3h") whose
// nine positions are physically staggered, and the synthetic external unit
// (id 255) whose bypass spools feed individual rack positions.
//
// Contract (from /api/state):
//   printer.ams[]            regular units; the rack has layout 'rack-3h' (id 32);
//                            the external unit has layout 'external' (id 255)
//   unit.slots[].slot        upstream assignment coordinate (0-based)
//   unit.slots[].position    1-based physical position (external only; null = generic)
//   unit.slots[].exists/name/color/spoolId
//
// No DOM access here so it can be tested under node --test.

export const RACK_LAYOUT = 'rack-3h';
export const EXTERNAL_LAYOUT = 'external';
export const EXTERNAL_ID = 255;
export const RACK_POSITIONS = 9;
/** Positions that physically have no external bypass path. */
export const NO_BYPASS = Object.freeze([2, 4]);

const sameId = (a, b) => a != null && b != null && a !== '' && String(a) === String(b);

function num(v) {
  if (v == null || v === '' || typeof v === 'boolean') return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

export const isRack = (ams) => !!ams && ams.layout === RACK_LAYOUT;
export const isExternal = (ams) => !!ams && (ams.layout === EXTERNAL_LAYOUT || num(ams.id) === EXTERNAL_ID);

/** An external slot only counts when the server actually reports something in it. */
export function isActiveExternal(slot) {
  if (!slot) return false;
  if (slot.exists === true) return true;
  if (typeof slot.name === 'string' && slot.name.trim()) return true;
  return slot.spoolId != null && slot.spoolId !== '';
}

/**
 * The nine physical rack cells in position order.
 * Bottom row holds odd positions 1,3,5,7,9; top row holds evens 2,4,6,8 shifted
 * half a tile right. On a 10-column grid every tile spans 2 columns and starts
 * at column == position.
 * Each cell: { position, row: 'top'|'bottom', column, kind: 'rack'|'external'|'missing', ams, slot }
 * Rack slots are matched by slot.slot + 1 === position, never by array order.
 */
export function rackCells(rack, external = null) {
  const rackSlots = Array.isArray(rack?.slots) ? rack.slots : [];
  const extSlots = Array.isArray(external?.slots) ? external.slots : [];
  const cells = [];
  for (let position = 1; position <= RACK_POSITIONS; position++) {
    const rackSlot = rackSlots.find((s) => num(s?.slot) != null && num(s.slot) + 1 === position) || null;
    const bypass = NO_BYPASS.includes(position)
      ? null
      : extSlots.find((s) => num(s?.position) === position && num(s?.slot) != null && isActiveExternal(s)) || null;
    let kind = 'missing';
    let ams = null;
    let slot = null;
    if (bypass) {
      kind = 'external';
      ams = external;
      slot = bypass;
    } else if (rackSlot) {
      kind = 'rack';
      ams = rack;
      slot = rackSlot;
    }
    cells.push({ position, row: position % 2 === 0 ? 'top' : 'bottom', column: position, kind, ams, slot });
  }
  return cells;
}

/**
 * How a printer's units should be drawn, in server order.
 * With a rack: the external unit is folded into the rack (no separate section).
 * Without one: every unit, the external one included, renders as a normal block.
 * Returns [{ kind: 'unit', ams } | { kind: 'rack', ams: rack, external, cells }].
 */
export function planUnits(amsList) {
  const list = Array.isArray(amsList) ? amsList : [];
  const rack = list.find(isRack);
  if (!rack) return list.map((ams) => ({ kind: 'unit', ams }));
  const external = list.find(isExternal) || null;
  return list
    .filter((a) => !isExternal(a))
    .map((ams) => (ams === rack
      ? { kind: 'rack', ams: rack, external, cells: rackCells(rack, external) }
      : { kind: 'unit', ams }));
}

/** Every slot a user can target on this printer, as { ams, slot, index }. */
export function targetableSlots(amsList) {
  const out = [];
  for (const unit of planUnits(amsList)) {
    if (unit.kind === 'rack') {
      for (const cell of unit.cells) {
        if (cell.kind !== 'missing') out.push({ ams: cell.ams, slot: cell.slot, index: cell.position - 1 });
      }
    } else {
      unit.ams.slots.forEach((slot, index) => out.push({ ams: unit.ams, slot, index }));
    }
  }
  return out;
}

/** True when a scan/route naming amsId should highlight this planned unit. */
export function unitMatches(unit, amsId) {
  if (amsId == null) return false;
  if (sameId(unit.ams.id, amsId)) return true;
  return unit.kind === 'rack' && !!unit.external && sameId(unit.external.id, amsId);
}

/** The id of the drawn block that represents amsId (the rack when 255 is folded into it). */
export function unitIdFor(amsList, amsId) {
  const unit = planUnits(amsList).find((u) => unitMatches(u, amsId));
  return unit ? unit.ams.id : amsId;
}

/** Number printed on a slot tile (physical position where known). */
export function displayPosition(ams, slot, index) {
  if (isRack(ams) && num(slot?.slot) != null) return num(slot.slot) + 1;
  if (isExternal(ams) && num(slot?.position) != null) return num(slot.position);
  return index + 1;
}

/** Human label for a slot, e.g. "AMS 1 · slot 3", "Rack · slot 6", "External bypass · slot 6". */
export function slotLabel(ams, slot, index) {
  const name = (v, fallback) => (v == null || v === '' ? fallback : String(v));
  const pos = displayPosition(ams, slot, index);
  if (isRack(ams)) return `${name(ams.name, 'Rack')} · slot ${pos}`;
  if (isExternal(ams)) {
    if (num(slot?.position) != null) return `External bypass · slot ${pos}`;
    const many = Array.isArray(ams.slots) && ams.slots.length > 1;
    return many ? `${name(ams.name, 'External')} · slot ${pos}` : name(ams.name, 'External spool');
  }
  return `${name(ams?.name, 'AMS')} · slot ${pos}`;
}
