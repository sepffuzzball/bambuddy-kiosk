"""In-process demo backend for the kiosk.

Used only when ``KIOSK_DEMO=1``.  It exposes the same interface the facade
expects from the upstream ``bambuddy.Live`` (``state``, ``create_spool``,
``assign``, ``thumbnail``) so the facade cannot tell it apart from the real
backend.

The fixtures (an ``H3C`` and an ``A1`` printer, a few spools and two storage
locations) are local; printer job illustrations are the bundled SVG files in
``web/``.  State lives on the instance, and since the facade holds one process
-wide singleton, mutations persist for the lifetime of the process.  There is
no automatic fallback to a real backend and no network access.
"""

from __future__ import annotations

import os

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")


def _slots(count: int):
    return [{"slot": i, "spoolId": None, "name": None} for i in range(count)]


def _rack_slots(count: int):
    """The rack AMS 3H unit (id 32) carries one tray per hotend (nine on the H3C)."""
    return [
        {"slot": i, "position": None, "exists": True, "name": None, "color": None, "spoolId": None}
        for i in range(count)
    ]


def _external_slots():
    """The synthetic external unit (id 255) bypass ports, keyed by assignment slot.

    Ext-1 is wire id 255 (slot 1, physical position 1), Ext-6 is wire id 250
    (slot 5, physical position 6) and Ext-9 is wire id 247 (slot 2, physical
    position 9). Positions 2 and 4 have no bypass path and are omitted.
    """
    return [
        {"slot": 1, "position": 1, "exists": True, "name": "TPU", "color": "#3de0ff", "spoolId": None},
        {"slot": 5, "position": 6, "exists": True, "name": "PETG", "color": "#ff3d9a", "spoolId": None},
        {"slot": 2, "position": 9, "exists": True, "name": "PLA", "color": "#ff3d3d", "spoolId": None},
    ]


def _seed_printers():
    return [
        {
            "id": 1,
            "name": "H3C Demo",
            "model": "H3C",
            "status": "printing",
            "job": "Benchy.gcode.3mf",
            "progress": 42,
            # Frontend-facing thumbnail URL; app.py serves it via Live.thumbnail().
            "thumbnail": "/api/printers/1/thumbnail",
            # Internal file used by Live.thumbnail(); not consumed by the frontend.
            "illustration": "demo-h3c.svg",
            "ams": [
                {"id": 32, "name": "AMS 3H", "layout": "rack-3h", "slots": _rack_slots(9)},
                {"id": 255, "name": "External", "layout": "external", "slots": _external_slots()},
            ],
        },
        {
            "id": 2,
            "name": "A1 Demo",
            "model": "A1",
            "status": "idle",
            # Frontend-facing thumbnail URL; app.py serves it via Live.thumbnail().
            "thumbnail": "/api/printers/2/thumbnail",
            # Internal file used by Live.thumbnail(); not consumed by the frontend.
            "illustration": "demo-a1.svg",
            "ams": [
                {"id": 0, "name": "AMS 1", "slots": _slots(4)},
            ],
        },
    ]


def _seed_spools():
    return [
        {"id": 1, "name": "PLA Basic - Black", "brand": "Bambu Lab", "material": "PLA", "color": "Black", "colorName": "Black", "weight": 1000, "location": None, "printer": None, "amsId": None, "slot": None},
        {"id": 2, "name": "PETG - White", "brand": "Bambu Lab", "material": "PETG", "color": "White", "colorName": "White", "weight": 1000, "location": None, "printer": None, "amsId": None, "slot": None},
        {"id": 3, "name": "PLA Matte - Azure", "brand": "Bambu Lab", "material": "PLA", "color": "Azure", "colorName": "Azure", "weight": 850, "location": 1, "printer": None, "amsId": None, "slot": None},
    ]


def _seed_locations():
    return [
        {"id": 1, "name": "Shelf-A1", "code": "SHELF-A1"},
        {"id": 2, "name": "Drawer-B2", "code": "DRAWER-B2"},
    ]


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _color_word(value):
    """Return ``value`` as a non-hex colour word, or None for a hex colour.

    The kiosk wizard always sends a hex CSS colour (``#RRGGBB``), so the demo
    has no colour name for a hex value. A non-hex word (e.g. ``"Red"``) is
    returned as-is so the label agent can print it as the colour name.
    """
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    v = s[1:] if s.startswith("#") else s
    if len(v) in (6, 8) and all(c in _HEX_DIGITS for c in v):
        return None
    return s


class Live:
    """Demo backend compatible with the facade's ``Live`` contract."""

    def __init__(self, **kwargs):
        self._printers = _seed_printers()
        self._spools = _seed_spools()
        self._locations = _seed_locations()
        self._next_id = max((s["id"] for s in self._spools), default=0) + 1

    def state(self):
        return {
            "printers": self._printers,
            "spools": self._spools,
            "locations": self._locations,
        }

    def create_spool(self, data):
        # The wizard ``name`` maps to a brand only when it matches an existing
        # spool's name (the seed inventory); otherwise the spool has no brand.
        # An explicit ``brand`` in the request overrides that fallback.
        brand = data.get("brand") or next(
            (s.get("brand") for s in self._spools if s.get("name") == data["name"]),
            None,
        )
        # An explicit ``colorName`` in the request is stored as-is; otherwise the
        # legacy fallback derives a non-hex colour word (None for a hex value).
        color_name = data.get("colorName") or _color_word(data["color"])
        spool = {
            "id": self._next_id,
            "name": data["name"],
            "brand": brand,
            "material": data["material"],
            "color": data["color"],
            "colorName": color_name,
            "weight": data["weight"],
            "location": None,
            "printer": None,
            "amsId": None,
            "slot": None,
        }
        self._next_id += 1
        self._spools.append(spool)
        return spool["id"]

    def _find_spool(self, spool_id):
        for spool in self._spools:
            if spool["id"] == spool_id:
                return spool
        return None

    def _printer(self, printer_id):
        for printer in self._printers:
            if printer["id"] == printer_id:
                return printer
        return None

    def _unassign(self, spool):
        # Clear any prior placement, including the slot's back-reference.
        for printer in self._printers:
            for ams in printer["ams"]:
                for slot in ams["slots"]:
                    if slot["spoolId"] == spool["id"]:
                        slot["spoolId"] = None
                        slot["name"] = None
        spool["location"] = None
        spool["printer"] = None
        spool["amsId"] = None
        spool["slot"] = None

    def assign(self, data):
        spool = self._find_spool(data["spoolId"])
        if spool is None:
            raise ValueError("spool not found")
        self._unassign(spool)

        if "locationId" in data:
            spool["location"] = data["locationId"]
            return

        printer = self._printer(data["printerId"])
        if printer is None:
            raise ValueError("printer not found")
        ams_id = data["amsId"]
        slot_index = data["slot"]
        ams = next((a for a in printer["ams"] if a["id"] == ams_id), None)
        if ams is None:
            raise ValueError("ams not found")
        slot = next((s for s in ams["slots"] if s["slot"] == slot_index), None)
        if slot is None:
            raise ValueError("slot not found")
        slot["spoolId"] = spool["id"]
        slot["name"] = spool["name"]
        spool["printer"] = data["printerId"]
        spool["amsId"] = ams_id
        spool["slot"] = slot_index

    def thumbnail(self, printer_id):
        for printer in self._printers:
            if printer["id"] == printer_id:
                path = os.path.join(WEB_DIR, printer["illustration"])
                with open(path, "rb") as handle:
                    return handle.read(), "image/svg+xml"
        raise KeyError(printer_id)
