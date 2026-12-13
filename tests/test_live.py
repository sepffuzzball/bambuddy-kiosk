"""Tests for the BAMBUddy server-side adapter (``bambuddy``).

The transport is mocked, so nothing touches the network. Tests assert the exact
outbound routes, methods and payloads, the ``X-API-Key`` header, that redirects
are not followed, that failures (auth, 404, 5xx) surface as typed exceptions,
that ``PRINTER_IDS`` filtering and destination rejection work, and that media is
size-bound and MIME-checked. The ``state()`` mapping is checked against the
upstream v1.3.2 response shapes, including a printer with no AMS units and an
AMS with no trays.
"""

from __future__ import annotations

import io
import json
import os
import unittest
import urllib.error
from unittest import mock

import bambuddy
from bambuddy import Live


def _json_body(obj):
    return json.dumps(obj).encode("utf-8")


class FakeResponse:
    """Minimal stand-in for ``http.client.HTTPResponse``."""

    def __init__(self, body=b"", status=200, headers=None):
        self.body = body if isinstance(body, bytes) else _json_body(body)
        self.status = status
        self.headers = dict(headers or {})
        self.closed = False

    def read(self, n=-1):
        if n is None or n < 0:
            data = self.body
            self.body = b""
            return data
        data = self.body[:n]
        self.body = self.body[n:]
        return data

    def close(self):
        self.closed = True


def _resp_json(obj, status=200, headers=None):
    return FakeResponse(_json_body(obj), status=status, headers=headers)


def _resp_bytes(data, status=200, headers=None):
    return FakeResponse(data, status=status, headers=headers)


def _resp_error(code, reason):
    """Build an ``HTTPError`` whose ``code`` is ``code`` for the transport to raise."""
    return urllib.error.HTTPError("https://bambuddy.example.com/api/v1/x", code, reason, {}, io.BytesIO(b""))


class RecordingTransport:
    """Captures every request and returns queued responses/exceptions."""

    def __init__(self, *responses):
        self.calls = []
        self._responses = list(responses)

    def __call__(self, req, timeout=None):
        self.calls.append(
            {
                "method": req.get_method(),
                "url": req.full_url,
                "data": req.data,
                "headers": dict(req.header_items()),
                "timeout": timeout,
            }
        )
        if not self._responses:
            return FakeResponse({})
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    @property
    def last(self):
        return self.calls[-1]


def make_live(transport, printer_ids=None):
    return Live(
        base_url="https://bambuddy.example.com",
        api_key="test-key-123",
        printer_ids=printer_ids,
        urlopen=transport,
    )


PRINTERS = [
    {"id": 1, "name": "Printer One"},
    {"id": 2, "name": "Printer Two"},
]


def status_fixture(pid=1, state="RUNNING", ams=None, connected=True):
    return {
        "id": pid,
        "name": "Printer One",
        "connected": connected,
        "state": state,
        "current_print": "Benchy.gcode.3mf",
        "subtask_name": "Benchy.gcode.3mf",
        "gcode_file": "Benchy.gcode.3mf",
        "progress": 42.5,
        "cover_url": f"/api/v1/printers/{pid}/cover",
        "ams": ams if ams is not None else [
            {
                "id": 2,
                "serial_number": "AMS-SN-1",
                "tray": [
                    {
                        "id": 0,
                        "tray_color": "1F1F1FFF",
                        "tray_type": "PLA",
                        "tray_sub_brands": "PLA Basic",
                        "tray_uuid": "AABBCCDD00112233445566778899AABB",
                        "exists": True,
                    },
                    {
                        "id": 1,
                        "tray_color": "",
                        "tray_type": "",
                        "tray_sub_brands": "",
                        "exists": False,
                    },
                ],
            }
        ],
    }


SPOOLS = [
    {
        "id": 10,
        "brand": "Sunlu",
        "material": "PLA",
        "color_name": "Black",
        "rgba": "1F1F1FFF",
        "storage_location": "Bin A",
        "tray_uuid": "aabbccdd00112233445566778899aabb",
    },
]

LOCATIONS = [
    {"id": 5, "name": "Bin A"},
    {"id": 6, "name": "Bin B"},
]

ASSIGNMENTS = [
    {"printer_id": 1, "ams_id": 2, "tray_id": 0, "spool_id": 10},
]


class ConfigTests(unittest.TestCase):
    def test_missing_env_raises(self):
        with mock.patch.dict(os.environ, {"BAMBUDDY_URL": "", "BAMBUDDY_API_KEY": ""}, clear=False):
            with self.assertRaises(bambuddy.ConfigError):
                Live()

    def test_non_http_url_raises(self):
        with self.assertRaises(bambuddy.ConfigError):
            Live(base_url="ftp://x", api_key="k")

    def test_api_prefix_appended_to_origin(self):
        live = Live(base_url="https://bambuddy.example.com", api_key="k")
        self.assertEqual(live.base_url, "https://bambuddy.example.com/api/v1")

    def test_api_prefix_preserved_when_present(self):
        live = Live(base_url="https://bambuddy.example.com/api/v1/", api_key="k")
        self.assertEqual(live.base_url, "https://bambuddy.example.com/api/v1")

    def test_printer_ids_parsing(self):
        self.assertEqual(Live._parse_printer_ids("1, 2 ,3"), {1, 2, 3})
        self.assertIsNone(Live._parse_printer_ids(""))
        self.assertIsNone(Live._parse_printer_ids(None))


class AuthAndRedirectTests(unittest.TestCase):
    def test_sends_x_api_key_header(self):
        transport = RecordingTransport(_resp_json(PRINTERS))
        live = make_live(transport)
        try:
            live._json("GET", "/printers/")
        except Exception:
            pass  # spools/status not provided; only assert the header on the call
        # urllib normalises header keys (``X-API-Key`` -> ``X-api-key``), so
        # compare case-insensitively.
        headers_lower = {k.lower(): v for k, v in transport.last["headers"].items()}
        self.assertEqual(headers_lower.get("x-api-key"), "test-key-123")

    def test_401_raises_auth_error(self):
        transport = RecordingTransport(_resp_error(401, "Unauthorized"))
        live = make_live(transport)
        with self.assertRaises(bambuddy.AuthError):
            live._json("GET", "/printers/")

    def test_403_raises_auth_error(self):
        transport = RecordingTransport(_resp_error(403, "Forbidden"))
        live = make_live(transport)
        with self.assertRaises(bambuddy.AuthError):
            live._json("GET", "/printers/")

    def test_404_raises_not_found(self):
        transport = RecordingTransport(_resp_error(404, "Not Found"))
        live = make_live(transport)
        with self.assertRaises(bambuddy.NotFoundError):
            live._json("GET", "/printers/1/status")

    def test_5xx_raises_unavailable(self):
        transport = RecordingTransport(_resp_error(503, "Unavailable"))
        live = make_live(transport)
        with self.assertRaises(bambuddy.UnavailableError):
            live._json("GET", "/printers/")

    def test_redirect_is_not_followed(self):
        # A 301 response must be surfaced, not followed by a second request.
        transport = RecordingTransport(_resp_error(301, "Moved Permanently"))
        live = make_live(transport)
        with self.assertRaises(bambuddy.UnavailableError):
            live._json("GET", "/printers/")
        self.assertEqual(len(transport.calls), 1)

    def test_network_error_raises_unavailable(self):
        transport = RecordingTransport(urllib.error.URLError("host down"))
        live = make_live(transport)
        with self.assertRaises(bambuddy.UnavailableError):
            live._json("GET", "/printers/")


class StateMappingTests(unittest.TestCase):
    def _responses_for_state(self, **overrides):
        spools = overrides.get("spools", SPOOLS)
        locations = overrides.get("locations", LOCATIONS)
        assignments = overrides.get("assignments", ASSIGNMENTS)
        printer_ids = overrides.get("printer_ids", [1, 2])
        statuses = overrides.get("statuses", None)
        return [
            _resp_json([p for p in PRINTERS if p["id"] in printer_ids]),
            _resp_json(spools),
            _resp_json(locations),
            _resp_json(assignments) if assignments is not None else _resp_json([]),
        ] + (statuses or [_resp_json(status_fixture(p)) for p in printer_ids])

    def test_state_maps_full_shape(self):
        transport = RecordingTransport(*self._responses_for_state(printer_ids=[1]))
        live = make_live(transport, printer_ids="1")
        state = live.state()

        self.assertEqual(set(state.keys()), {"printers", "spools", "locations"})
        self.assertEqual(len(state["printers"]), 1)
        printer = state["printers"][0]
        self.assertEqual(printer["id"], 1)
        self.assertEqual(printer["name"], "Printer One")
        self.assertEqual(printer["status"], "RUNNING")
        self.assertEqual(printer["job"], "Benchy.gcode.3mf")
        self.assertEqual(printer["progress"], 42.5)
        self.assertEqual(printer["thumbnail"], "/api/printers/1/thumbnail")

        ams = printer["ams"]
        self.assertEqual(len(ams), 1)
        self.assertEqual(ams[0]["id"], 2)
        self.assertEqual(ams[0]["name"], "AMS-SN-1")
        slots = ams[0]["slots"]
        self.assertEqual([s["slot"] for s in slots], [0, 1])
        self.assertEqual(slots[0]["name"], "PLA Basic")
        self.assertEqual(slots[0]["color"], "#1F1F1FFF")
        self.assertEqual(slots[0]["exists"], True)
        self.assertEqual(slots[0]["spoolId"], 10)
        self.assertEqual(slots[1]["name"], "")
        self.assertEqual(slots[1]["exists"], False)
        self.assertEqual(slots[1]["spoolId"], None)

        self.assertEqual(len(state["spools"]), 1)
        spool = state["spools"][0]
        self.assertEqual(spool["id"], 10)
        self.assertEqual(spool["name"], "Sunlu PLA Black")
        self.assertEqual(spool["material"], "PLA")
        self.assertEqual(spool["color"], "#1F1F1FFF")
        self.assertEqual(spool["location"], "Bin A")

        self.assertEqual(len(state["locations"]), 2)
        self.assertEqual(state["locations"][0], {"id": 5, "name": "Bin A"})

    def test_state_maps_spool_brand_and_color_name(self):
        # The adapter must surface the upstream ``brand`` and ``color_name`` as a
        # separate ``brand`` and ``colorName`` so the facade/label agent can print
        # them independently of the computed ``name`` and the hex ``color``.
        transport = RecordingTransport(*self._responses_for_state(printer_ids=[1]))
        live = make_live(transport, printer_ids="1")
        spool = live.state()["spools"][0]
        self.assertEqual(spool["brand"], "Sunlu")
        self.assertEqual(spool["colorName"], "Black")
        self.assertEqual(spool["material"], "PLA")
        self.assertEqual(spool["color"], "#1F1F1FFF")
        self.assertEqual(spool["name"], "Sunlu PLA Black")

    def test_state_spool_missing_brand_and_color_name_are_none(self):
        # A spool with no upstream brand or colour word still emits ``brand`` and
        # ``colorName`` keys, both None, and keeps the existing fields intact.
        spools = [
            {
                "id": 12,
                "material": "PETG",
                "rgba": "00FF00FF",
                "storage_location": "Bin B",
            },
        ]
        transport = RecordingTransport(*self._responses_for_state(printer_ids=[1], spools=spools))
        live = make_live(transport, printer_ids="1")
        spool = live.state()["spools"][0]
        self.assertEqual(spool["brand"], None)
        self.assertEqual(spool["colorName"], None)
        self.assertEqual(spool["material"], "PETG")
        self.assertEqual(spool["color"], "#00FF00FF")
        self.assertEqual(spool["id"], 12)
        self.assertEqual(spool["location"], "Bin B")

    def test_state_with_zero_ams_and_slots(self):
        status = {
            **status_fixture(pid=1, state="IDLE"),
            "current_print": None,
            "subtask_name": None,
            "gcode_file": None,
            "progress": None,
            "ams": [],
        }
        transport = RecordingTransport(*self._responses_for_state(printer_ids=[1], statuses=[_resp_json(status)]))
        live = make_live(transport, printer_ids="1")
        state = live.state()
        printer = state["printers"][0]
        self.assertEqual(printer["ams"], [])
        self.assertEqual(printer["thumbnail"], None)
        self.assertEqual(printer["job"], None)
        self.assertEqual(printer["progress"], None)

    def test_state_printer_not_connected_uses_offline_status(self):
        status = {
            "id": 1,
            "name": "Printer One",
            "connected": False,
            "state": None,
            "current_print": None,
            "subtask_name": None,
            "gcode_file": None,
            "progress": None,
            "ams": [],
        }
        transport = RecordingTransport(*self._responses_for_state(printer_ids=[1], statuses=[_resp_json(status)]))
        live = make_live(transport, printer_ids="1")
        state = live.state()
        self.assertEqual(state["printers"][0]["status"], "offline")

    def test_state_thumbnail_requires_active_and_cover_url(self):
        # A running print with no cover_url must not offer a thumbnail (no raw
        # upstream URL passthrough), and an idle print must never show one even
        # when cover_url is set. The state must never carry the cover_url value.
        running_no_cover = {
            **status_fixture(pid=1, state="RUNNING"),
            "cover_url": None,
        }
        idle_with_cover = {
            **status_fixture(pid=1, state="IDLE"),
            "cover_url": "/api/v1/printers/1/cover",
            "current_print": None,
            "subtask_name": None,
            "gcode_file": None,
        }

        def _state_for(status):
            transport = RecordingTransport(
                _resp_json(PRINTERS[:1]),
                _resp_json(SPOOLS),
                _resp_json(LOCATIONS),
                _resp_json([]),
                _resp_json(status),
            )
            return make_live(transport, printer_ids="1").state()

        self.assertEqual(_state_for(running_no_cover)["printers"][0]["thumbnail"], None)
        self.assertEqual(_state_for(idle_with_cover)["printers"][0]["thumbnail"], None)

        # A running, cover-bearing printer yields only our kiosk route, never the
        # upstream cover URL.
        state = _state_for(status_fixture(pid=1, state="RUNNING"))
        self.assertEqual(state["printers"][0]["thumbnail"], "/api/printers/1/thumbnail")
        rendered = json.dumps(state)
        self.assertNotIn("/api/v1/printers/1/cover", rendered)
        self.assertNotIn("cover_url", rendered)

    def test_state_no_match_without_assignments_permission(self):
        # The API key cannot read /inventory/assignments. Strictly no RFID/UUID
        # matching: even though the spool tray_uuid matches the tray, the slot
        # must NOT infer a spool -- it stays None.
        responses = [
            _resp_json(PRINTERS[:1]),
            _resp_json(SPOOLS),
            _resp_json(LOCATIONS),
            _resp_error(403, "Forbidden"),
            _resp_json(status_fixture(pid=1)),
        ]
        transport = RecordingTransport(*responses)
        live = make_live(transport, printer_ids="1")
        state = live.state()
        slot = state["printers"][0]["ams"][0]["slots"][0]
        self.assertEqual(slot["spoolId"], None)

    def test_state_tag_and_uuid_never_match_without_assignment(self):
        # The spool carries a tray_uuid/tag_uid equal to the slot's, but there is
        # no assignment row for that printer/AMS/tray. Without an assignment the
        # slot must stay empty -- no NFC/RFID inference.
        spools = [
            {
                "id": 10,
                "brand": "Sunlu",
                "material": "PLA",
                "color_name": "Black",
                "rgba": "1F1F1FFF",
                "storage_location": "Bin A",
                "tray_uuid": "AABBCCDD00112233445566778899AABB",
                "tag_uid": "AABBCCDD",
            },
        ]
        responses = [
            _resp_json(PRINTERS[:1]),
            _resp_json(spools),
            _resp_json(LOCATIONS),
            _resp_json([]),  # assignments present but empty for this slot
            _resp_json(status_fixture(pid=1)),
        ]
        transport = RecordingTransport(*responses)
        live = make_live(transport, printer_ids="1")
        state = live.state()
        self.assertEqual(state["printers"][0]["ams"][0]["slots"][0]["spoolId"], None)

    def test_state_filters_by_printer_ids(self):
        transport = RecordingTransport(*self._responses_for_state(printer_ids=[1]))
        live = make_live(transport, printer_ids="1,3")
        state = live.state()
        self.assertEqual([p["id"] for p in state["printers"]], [1])

    def test_state_paged_spools_followed(self):
        page1 = {"results": [{"id": 10, "brand": "A", "material": "PLA"}], "next": "https://bambuddy.example.com/api/v1/inventory/spools?page=2"}
        page2 = {"results": [{"id": 11, "brand": "B", "material": "PETG"}], "next": None}
        transport = RecordingTransport(
            _resp_json(PRINTERS[:1]),
            _resp_json(page1),
            _resp_json(page2),
            _resp_json(LOCATIONS),
            _resp_json([]),
            _resp_json(status_fixture(pid=1)),
        )
        live = make_live(transport, printer_ids="1")
        state = live.state()
        self.assertEqual(len(state["spools"]), 2)
        # The paginated ``next`` must be requested intact -- never doubly
        # prefixed with the base URL.
        self.assertEqual(
            transport.calls[1]["url"],
            "https://bambuddy.example.com/api/v1/inventory/spools",
        )
        self.assertEqual(
            transport.calls[2]["url"],
            "https://bambuddy.example.com/api/v1/inventory/spools?page=2",
        )

    def test_state_paged_spools_external_next_resolved_in_origin(self):
        # A ``next`` pointing at an external host must be resolved against the
        # configured origin rather than being followed off-box.
        page1 = {
            "results": [{"id": 10, "brand": "A", "material": "PLA"}],
            "next": "https://cdn.elsewhere.example/inventory/spools?page=2",
        }
        page2 = {"results": [{"id": 11, "brand": "B", "material": "PETG"}], "next": None}
        transport = RecordingTransport(
            _resp_json(PRINTERS[:1]),
            _resp_json(page1),
            _resp_json(page2),
            _resp_json(LOCATIONS),
            _resp_json([]),
            _resp_json(status_fixture(pid=1)),
        )
        live = make_live(transport, printer_ids="1")
        state = live.state()
        self.assertEqual(len(state["spools"]), 2)
        self.assertEqual(
            transport.calls[2]["url"],
            "https://bambuddy.example.com/api/v1/inventory/spools?page=2",
        )


class RackExternalTests(unittest.TestCase):
    """The AMS 3H rack (unit 32) and synthetic external (unit 255) shaping.

    The upstream serialises ``status.vt_tray`` with one entry per external input:
    the H3C reports all nine, but only the ports that carry filament or a known
    assignment are real bypass paths. Positions 2 and 4 have no bypass at all.
    The adapter must only advertise the real ones so the facade validation cannot
    accept a write to a port with no bypass, while a regular printer must keep its
    reported empty external inputs (254/255) assignable.
    """

    def _rack_status(self, pid=1):
        def blank():
            return {"tray_color": "00000000", "tray_type": "", "tray_sub_brands": "", "remain": -1, "exists": None}

        return {
            "id": pid,
            "name": "H3C One",
            "model": "H3C",
            "connected": True,
            "state": "RUNNING",
            "current_print": None,
            "subtask_name": None,
            "gcode_file": None,
            "progress": None,
            "cover_url": None,
            "ams": [
                {
                    "id": 32,
                    "serial_number": "Z-3H",
                    "tray": [
                        {"id": i, "exists": True, "tray_type": "PLA", "tray_sub_brands": "PLA"}
                        for i in range(9)
                    ],
                }
            ],
            "vt_tray": [
                {"id": 255, "tray_color": "FFFFFFFF", "tray_type": "TPU", "tray_sub_brands": "TPU 95A", "remain": 1320},  # Ext-1
                {"id": 254, **blank()},  # position 2, no bypass
                {"id": 253, **blank()},  # position 3
                {"id": 252, **blank()},  # position 4, no bypass
                {"id": 251, **blank()},  # position 5
                {"id": 250, "tray_color": "1F1F1FFF", "tray_type": "TPU", "tray_sub_brands": "TPU 95A", "remain": 900},  # Ext-6
                {"id": 249, **blank()},  # position 7
                {"id": 248, **blank()},  # position 8
                {"id": 247, **blank()},  # position 9
            ],
        }

    def _state_for(self, statuses, printer=None):
        printer = printer or {"id": 1, "name": "H3C One", "model": "H3C"}
        responses = [
            _resp_json([printer]),
            _resp_json(SPOOLS),
            _resp_json(LOCATIONS),
            _resp_json([]),  # no assignments
            _resp_json(statuses),
        ]
        live = make_live(RecordingTransport(*responses), printer_ids="1")
        return live.state()["printers"][0]

    def test_rack_filters_inactive_placeholders(self):
        # Nine raw vt entries, only two populated. The external unit must only
        # advertise the two real bypass ports: positions 2 and 4 (ids 254/252)
        # have no bypass path, and the blank placeholders carry no filament.
        printer = self._state_for(self._rack_status())

        self.assertEqual(printer["model"], "H3C")
        ams = printer["ams"]
        rack = next(a for a in ams if a["id"] == 32)
        self.assertEqual(rack["name"], "AMS 3H")
        self.assertEqual(rack["layout"], "rack-3h")
        self.assertEqual(rack["slots"][0]["slot"], 0)
        self.assertEqual(len(rack["slots"]), 9)

        ext = next(a for a in ams if a["id"] == 255)
        self.assertEqual(ext["name"], "External")
        self.assertEqual(ext["layout"], "external")
        # Only Ext-1 (slot 1 / position 1) and Ext-6 (slot 5 / position 6) remain.
        self.assertEqual([s["slot"] for s in ext["slots"]], [1, 5])
        self.assertEqual([s["position"] for s in ext["slots"]], [1, 6])
        self.assertEqual([s["name"] for s in ext["slots"]], ["TPU 95A", "TPU 95A"])
        # No colour is fabricated for a blank placeholder and none leaks through.
        self.assertEqual(ext["slots"][0]["color"], "#FFFFFFFF")
        self.assertTrue(all("0" * 8 not in (s["color"] or "") for s in ext["slots"]))

    def test_rack_never_derives_position_from_assignment_slot(self):
        printer = self._state_for(self._rack_status())
        ext = next(a for a in printer["ams"] if a["id"] == 255)
        # Ext-6 stores under assignment slot 5 but faces physical position 6;
        # the two coordinates are unrelated.
        six = next(s for s in ext["slots"] if s["slot"] == 5)
        self.assertEqual(six["position"], 6)
        self.assertEqual(six["slot"], 5)

    def test_rack_keeps_placeholder_with_known_assignment(self):
        # A blank placeholder that holds a manual assignment is a real bypass even
        # without a filament label.
        status = self._rack_status()
        for vt in status["vt_tray"]:
            if vt["id"] == 247:
                vt["tray_color"] = "00000000"
                vt["tray_type"] = ""
                vt["tray_sub_brands"] = ""
        responses = [
            _resp_json([{"id": 1, "name": "H3C One", "model": "H3C"}]),
            _resp_json(SPOOLS),
            _resp_json(LOCATIONS),
            _resp_json([{"printer_id": 1, "ams_id": 255, "tray_id": 2, "spool_id": 10}]),
            _resp_json(status),
        ]
        live = make_live(RecordingTransport(*responses), printer_ids="1")
        printer = live.state()["printers"][0]
        ext = next(a for a in printer["ams"] if a["id"] == 255)
        nine = next(s for s in ext["slots"] if s["slot"] == 2)
        self.assertEqual(nine["position"], 9)
        self.assertEqual(nine["spoolId"], 10)
        self.assertTrue(nine["name"] == "")

    def test_non_rack_keeps_empty_external_targets(self):
        # On a regular printer only the generic 254/255 inputs are reported; even
        # when empty they stay in the unit so an empty external port is assignable.
        status = {
            "id": 1,
            "name": "A1 One",
            "model": "A1",
            "connected": True,
            "state": "IDLE",
            "current_print": None,
            "subtask_name": None,
            "gcode_file": None,
            "progress": None,
            "cover_url": None,
            "ams": [],
            "vt_tray": [
                {"id": 254, "tray_color": "00000000", "tray_type": "", "tray_sub_brands": "", "remain": -1},
                {"id": 255, "tray_color": "00000000", "tray_type": "", "tray_sub_brands": "", "remain": -1},
            ],
        }
        printer = self._state_for(status, printer={"id": 1, "name": "A1 One", "model": "A1"})
        ext = next(a for a in printer["ams"] if a["id"] == 255)
        self.assertEqual(ext["layout"], "external")
        # Both generic external inputs are kept, with no rack position.
        self.assertEqual([s["slot"] for s in ext["slots"]], [0, 1])
        self.assertEqual([s["position"] for s in ext["slots"]], [None, None])

    def test_external_identity_helpers(self):
        # The global tray id -> assignment slot / physical position tables.
        self.assertEqual(Live._external_slot_index(254), 0)
        self.assertEqual(Live._external_slot_index(255), 1)
        self.assertEqual(Live._external_slot_index(247), 2)
        self.assertEqual(Live._external_slot_index(253), 8)
        self.assertIsNone(Live._external_slot_index(246))
        self.assertEqual(Live._external_position(255), 1)
        self.assertEqual(Live._external_position(247), 9)
        self.assertEqual(Live._external_position(250), 6)

    def test_external_presence_requires_content(self):
        present = Live._external_slot_present
        # Explicit true, a real material/sub-brand, or a known assignment count.
        self.assertTrue(present(True, "", None))
        self.assertTrue(present(None, "TPU", None))
        self.assertTrue(present(None, "", 10))
        # An explicit false neither adds nor removes presence.
        self.assertTrue(present(False, "TPU", None))
        self.assertFalse(present(False, "", None))
        self.assertFalse(present(None, "", None))
        self.assertFalse(present(None, "   ", None))


class CreateSpoolTests(unittest.TestCase):
    def test_create_spool_posts_payload_and_returns_id(self):
        transport = RecordingTransport(_resp_json({"id": 99, "material": "PLA"}))
        live = make_live(transport)
        spool_id = live.create_spool({"name": "Sunlu", "material": "PLA", "color": "#1f1f1f", "weight": 1000})

        call = transport.last
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], "https://bambuddy.example.com/api/v1/inventory/spools")
        self.assertEqual(
            json.loads(call["data"]),
            {"material": "PLA", "brand": "Sunlu", "rgba": "1F1F1FFF", "label_weight": 1000},
        )
        self.assertEqual(spool_id, 99)

    def test_create_spool_requires_material(self):
        live = make_live(RecordingTransport())
        with self.assertRaises(ValueError):
            live.create_spool({"name": "X", "color": "#000000", "weight": 500})

    def test_create_spool_defaults_weight(self):
        transport = RecordingTransport(_resp_json({"id": 7}))
        live = make_live(transport)
        live.create_spool({"name": "X", "material": "PETG", "color": None, "weight": None})
        # ``name`` is stored as the spool brand, and a missing weight falls back
        # to the nominal label weight (never a used weight).
        self.assertEqual(
            json.loads(transport.last["data"]),
            {"material": "PETG", "brand": "X", "label_weight": 1000},
        )

    def test_create_spool_uses_supplied_brand_not_name(self):
        # When an explicit ``brand`` is given it is stored as the upstream brand,
        # replacing (not combined with) the legacy ``name``-as-brand behaviour.
        transport = RecordingTransport(_resp_json({"id": 9}))
        live = make_live(transport)
        live.create_spool({"name": "Sunlu", "brand": "Bambu Lab", "material": "PLA", "color": "#1f1f1f", "weight": 1000})
        self.assertEqual(
            json.loads(transport.last["data"]),
            {"material": "PLA", "brand": "Bambu Lab", "rgba": "1F1F1FFF", "label_weight": 1000},
        )

    def test_create_spool_forwards_color_name_when_supplied(self):
        # A supplied ``colorName`` is sent upstream as ``color_name``.
        transport = RecordingTransport(_resp_json({"id": 9}))
        live = make_live(transport)
        live.create_spool({"name": "Sunlu", "material": "PLA", "color": "#1f1f1f", "weight": 1000, "colorName": "Jade White"})
        self.assertEqual(
            json.loads(transport.last["data"]),
            {"material": "PLA", "brand": "Sunlu", "rgba": "1F1F1FFF", "label_weight": 1000, "color_name": "Jade White"},
        )

    def test_create_spool_omits_color_name_and_uses_name_brand_when_absent(self):
        # Without ``brand`` or ``colorName``, name still becomes the brand and no
        # ``color_name`` key is sent (unchanged legacy behaviour).
        transport = RecordingTransport(_resp_json({"id": 9}))
        live = make_live(transport)
        live.create_spool({"name": "Sunlu", "material": "PLA", "color": "#1f1f1f", "weight": 1000})
        payload = json.loads(transport.last["data"])
        self.assertEqual(payload["brand"], "Sunlu")
        self.assertNotIn("color_name", payload)


class AssignTests(unittest.TestCase):
    def _calls(self, transport):
        return [(c["method"], c["url"], json.loads(c["data"]) if c["data"] is not None else None) for c in transport.calls]

    def test_assign_bin_reads_then_patches_then_cleans_prior_slot(self):
        # Spool 10 currently occupies printer 1 AMS2-T0. Placing it in bin 5 must
        # (1) read assignments, (2) PATCH the bin, (3) re-read assignments, and
        # (4) delete only that deprecated slot.
        prior = [{"printer_id": 1, "ams_id": 2, "tray_id": 0, "spool_id": 10}]
        transport = RecordingTransport(
            _resp_json(prior),                    # authoritative read
            _resp_json({"id": 10, "location_id": 5}),  # PATCH bin
            _resp_json(prior),                    # fresh read
            _resp_json({"status": "deleted"}),    # DELETE slot
        )
        live = make_live(transport)
        live.assign({"spoolId": 10, "locationId": 5})

        calls = self._calls(transport)
        self.assertEqual(
            calls,
            [
                ("GET", "https://bambuddy.example.com/api/v1/inventory/assignments", None),
                ("PATCH", "https://bambuddy.example.com/api/v1/inventory/spools/10", {"location_id": 5}),
                ("GET", "https://bambuddy.example.com/api/v1/inventory/assignments", None),
                ("DELETE", "https://bambuddy.example.com/api/v1/inventory/assignments/1/2/0", None),
            ],
        )

    def test_assign_bin_skips_slot_that_no_longer_holds_spool(self):
        # The slot was reassigned between the two reads, so cleanup must not
        # delete it.
        prior = [{"printer_id": 1, "ams_id": 2, "tray_id": 0, "spool_id": 10}]
        fresh = [{"printer_id": 1, "ams_id": 2, "tray_id": 0, "spool_id": 99}]
        transport = RecordingTransport(
            _resp_json(prior),
            _resp_json({"id": 10, "location_id": 5}),
            _resp_json(fresh),
        )
        live = make_live(transport)
        live.assign({"spoolId": 10, "locationId": 5})
        methods = [c["method"] for c in transport.calls]
        self.assertEqual(methods, ["GET", "PATCH", "GET"])
        self.assertNotIn("DELETE", methods)

    def test_assign_bin_no_prior_slot_just_patches(self):
        transport = RecordingTransport(
            _resp_json([]),
            _resp_json({"id": 10, "location_id": 5}),
            _resp_json([]),
        )
        live = make_live(transport)
        live.assign({"spoolId": 10, "locationId": 5})
        methods = [c["method"] for c in transport.calls]
        self.assertEqual(methods, ["GET", "PATCH", "GET"])

    def test_assign_bin_rejects_out_of_scope_prior_slot(self):
        # A prior slot on printer 2 is outside PRINTER_IDS="1"; reject before
        # any write.
        prior = [{"printer_id": 2, "ams_id": 0, "tray_id": 0, "spool_id": 10}]
        transport = RecordingTransport(_resp_json(prior))
        live = make_live(transport, printer_ids="1")
        with self.assertRaises(bambuddy.UnknownDestinationError):
            live.assign({"spoolId": 10, "locationId": 5})
        self.assertEqual([c["method"] for c in transport.calls], ["GET"])

    def test_assign_bin_assignments_read_failure_fails_closed(self):
        # Cannot read assignments -> nothing is written.
        transport = RecordingTransport(_resp_error(503, "Unavailable"))
        live = make_live(transport)
        with self.assertRaises(bambuddy.UnavailableError):
            live.assign({"spoolId": 10, "locationId": 5})
        self.assertEqual(len(transport.calls), 1)

    def test_assign_bin_cleanup_failure_reports_partial(self):
        # The bin PATCH succeeded but the slot DELETE failed: partial outcome.
        prior = [{"printer_id": 1, "ams_id": 2, "tray_id": 0, "spool_id": 10}]
        transport = RecordingTransport(
            _resp_json(prior),
            _resp_json({"id": 10, "location_id": 5}),
            _resp_json(prior),
            _resp_error(500, "boom"),
        )
        live = make_live(transport)
        with self.assertRaises(bambuddy.PlacementCleanupError):
            live.assign({"spoolId": 10, "locationId": 5})

    def test_assign_bin_refresh_read_failure_reports_partial(self):
        # Bin set but the post-write refresh fails: partial, not success.
        prior = [{"printer_id": 1, "ams_id": 2, "tray_id": 0, "spool_id": 10}]
        transport = RecordingTransport(
            _resp_json(prior),
            _resp_json({"id": 10, "location_id": 5}),
            _resp_error(503, "Unavailable"),
        )
        live = make_live(transport)
        with self.assertRaises(bambuddy.PlacementCleanupError):
            live.assign({"spoolId": 10, "locationId": 5})

    def test_assign_slot_posts_move_then_clears_bin(self):
        # Assigning spool 10 to printer 1 AMS2-T3 must: read assignments, POST
        # the move, then PATCH the spool to clear the stale bin.
        transport = RecordingTransport(
            _resp_json([]),                       # authoritative read (no prior slots)
            _resp_json({"id": 1}),                # POST assignment
            _resp_json({"id": 10, "location_id": None, "storage_location": None}),  # PATCH clear bin
        )
        live = make_live(transport, printer_ids="1")
        live.assign({"spoolId": 10, "printerId": 1, "amsId": 2, "slot": 3})

        calls = self._calls(transport)
        self.assertEqual(
            calls,
            [
                ("GET", "https://bambuddy.example.com/api/v1/inventory/assignments", None),
                (
                    "POST",
                    "https://bambuddy.example.com/api/v1/inventory/assignments",
                    {"spool_id": 10, "printer_id": 1, "ams_id": 2, "tray_id": 3, "move": True},
                ),
                (
                    "PATCH",
                    "https://bambuddy.example.com/api/v1/inventory/spools/10",
                    {"location_id": None, "storage_location": None},
                ),
            ],
        )

    def test_assign_external_slot_forwards_slot_index(self):
        # The external unit's assignment coordinate is a slot index (0-8), never
        # the physical position. Assigning to Ext-9 (assignment slot 2) must POST
        # tray_id=2, not position 9, because upstream stores external assignments
        # under the slot index and translates only for fingerprinting.
        transport = RecordingTransport(
            _resp_json([]),                    # authoritative read
            _resp_json({"id": 1}),             # POST assignment
            _resp_json({"id": 10, "location_id": None, "storage_location": None}),  # PATCH clear bin
        )
        live = make_live(transport, printer_ids="1")
        live.assign({"spoolId": 10, "printerId": 1, "amsId": 255, "slot": 2})

        calls = self._calls(transport)
        self.assertEqual(
            calls[1],
            (
                "POST",
                "https://bambuddy.example.com/api/v1/inventory/assignments",
                {"spool_id": 10, "printer_id": 1, "ams_id": 255, "tray_id": 2, "move": True},
            ),
        )
        self.assertEqual(
            calls[2],
            (
                "PATCH",
                "https://bambuddy.example.com/api/v1/inventory/spools/10",
                {"location_id": None, "storage_location": None},
            ),
        )

    def test_assign_slot_rejects_out_of_scope_source_or_destination(self):
        # Destination printer 2 is outside PRINTER_IDS="1" -> reject before any
        # write.
        transport = RecordingTransport()
        live = make_live(transport, printer_ids="1")
        with self.assertRaises(bambuddy.UnknownDestinationError):
            live.assign({"spoolId": 10, "printerId": 2, "amsId": 0, "slot": 0})
        self.assertEqual(len(transport.calls), 0)

    def test_assign_slot_rejects_out_of_scope_prior_slot(self):
        # Destination (printer 1) is allowed, but a prior slot on printer 2 is
        # not; reject before POST.
        prior = [{"printer_id": 2, "ams_id": 0, "tray_id": 0, "spool_id": 10}]
        transport = RecordingTransport(_resp_json(prior))
        live = make_live(transport, printer_ids="1")
        with self.assertRaises(bambuddy.UnknownDestinationError):
            live.assign({"spoolId": 10, "printerId": 1, "amsId": 2, "slot": 3})
        self.assertEqual([c["method"] for c in transport.calls], ["GET"])

    def test_assign_to_unknown_location_surfaces_upstream_rejection(self):
        # A valid assignments read, then the bin PATCH rejects with 400.
        transport = RecordingTransport(
            _resp_json([]),
            _resp_error(400, "Location 999 not found"),
        )
        live = make_live(transport)
        with self.assertRaises(bambuddy.UnavailableError):
            live.assign({"spoolId": 10, "locationId": 999})

    def test_assign_requires_ids(self):
        live = make_live(RecordingTransport())
        with self.assertRaises(ValueError):
            live.assign({"locationId": 5})


class ThumbnailTests(unittest.TestCase):
    PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32

    def test_thumbnail_returns_bytes_and_mime(self):
        transport = RecordingTransport(_resp_bytes(self.PNG, headers={"Content-Type": "image/png"}))
        live = make_live(transport, printer_ids="1")
        data, mime = live.thumbnail(1)
        self.assertEqual(data, self.PNG)
        self.assertEqual(mime, "image/png")
        self.assertEqual(transport.last["url"], "https://bambuddy.example.com/api/v1/printers/1/cover")

    def test_thumbnail_rejects_disallowed_printer(self):
        live = make_live(RecordingTransport(), printer_ids="1")
        with self.assertRaises(bambuddy.UnknownDestinationError):
            live.thumbnail(3)

    def test_thumbnail_rejects_oversized_declared(self):
        transport = RecordingTransport(
            _resp_bytes(self.PNG, headers={"Content-Type": "image/png", "Content-Length": str(99999999)})
        )
        live = make_live(transport)
        with self.assertRaises(bambuddy.MediaError):
            live.thumbnail(1)

    def test_thumbnail_rejects_non_image_mime(self):
        transport = RecordingTransport(_resp_bytes(self.PNG, headers={"Content-Type": "text/plain"}))
        live = make_live(transport)
        with self.assertRaises(bambuddy.MediaError):
            live.thumbnail(1)

    def test_thumbnail_sniffs_mime_when_header_missing(self):
        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 16
        transport = RecordingTransport(_resp_bytes(jpeg, headers={}))
        live = make_live(transport)
        data, mime = live.thumbnail(1)
        self.assertEqual(data, jpeg)
        self.assertEqual(mime, "image/jpeg")

    def test_thumbnail_rejects_unknown_content(self):
        transport = RecordingTransport(_resp_bytes(b"\x00\x01\x02", headers={}))
        live = make_live(transport)
        with self.assertRaises(bambuddy.MediaError):
            live.thumbnail(1)

    def test_thumbnail_rejects_svg_mime(self):
        # An image/svg+xml Content-Type is not a raster we accept, even though it
        # is an ``image/*`` type.
        svg = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
        transport = RecordingTransport(_resp_bytes(svg, headers={"Content-Type": "image/svg+xml"}))
        live = make_live(transport)
        with self.assertRaises(bambuddy.MediaError):
            live.thumbnail(1)

    def test_thumbnail_rejects_declared_mime_mismatch(self):
        # Declared PNG but the body is JPEG: reject the mismatch.
        jpeg = b"\xff\xd8\xff\xe0" + b"0" * 16
        transport = RecordingTransport(_resp_bytes(jpeg, headers={"Content-Type": "image/png"}))
        live = make_live(transport)
        with self.assertRaises(bambuddy.MediaError):
            live.thumbnail(1)

    def test_thumbnail_rejects_mismatched_declared_unknown_content(self):
        # Declared JPEG but the body is not a raster at all.
        transport = RecordingTransport(
            _resp_bytes(b"\x00\x01\x02", headers={"Content-Type": "image/jpeg"})
        )
        live = make_live(transport)
        with self.assertRaises(bambuddy.MediaError):
            live.thumbnail(1)

    def test_thumbnail_closes_response_on_failure(self):
        # The response must always be closed, even when the MIME check fails.
        resp = _resp_bytes(self.PNG, headers={"Content-Type": "text/plain"})
        transport = RecordingTransport(resp)
        live = make_live(transport)
        with self.assertRaises(bambuddy.MediaError):
            live.thumbnail(1)
        self.assertTrue(resp.closed)

    def test_thumbnail_closes_response_on_success(self):
        resp = _resp_bytes(self.PNG, headers={"Content-Type": "image/png"})
        transport = RecordingTransport(resp)
        live = make_live(transport)
        data, mime = live.thumbnail(1)
        self.assertEqual((data, mime), (self.PNG, "image/png"))
        self.assertTrue(resp.closed)


if __name__ == "__main__":
    unittest.main()
