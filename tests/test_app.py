"""Tests for the bambuddy-kiosk Flask facade.

Run from the repo root:

    python -m unittest discover -s tests -p test_app.py

The tests mock the upstream ``bambuddy`` backend via a FakeLive, exercise the
in-process demo backend (``KIOSK_DEMO=1``) for mutation persistence, and cover
scan parsing, idempotency, security (cross-origin, content-type, credential and
token hygiene) and sanitised error paths.
"""

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import bambuddy  # noqa: F401  (provides PlacementCleanupError for a partial test)
import requests  # noqa: F401  (label-agent failure mapping)

# Ensure the repo root is importable when discovery is started elsewhere.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_mod  # noqa: E402
import demo  # noqa: E402


class StubResponse:
    def __init__(self, status):
        self.status_code = status
        self.ok = 200 <= status < 300
        self.text = ""
        self.content = b""


class FakeLive:
    """Minimal, fully local stand-in for ``bambuddy.Live``.

    Deliberately lives in this module (module name ``test_app``) so the facade's
    ``_is_demo()`` returns False for it.
    """

    def __init__(self):
        def ams(aid):
            return {"id": aid, "name": f"AMS {aid}", "slots": [{"slot": i, "spoolId": None, "name": None} for i in range(4)]}

        def spool(sid, name):
            return {"id": sid, "name": name, "material": "PLA", "color": "Red", "weight": 1000, "location": None, "printer": None, "amsId": None, "slot": None}

        self.printers = [
            {"id": 1, "name": "P1", "ams": [ams(0), ams(2)]},
            {"id": 2, "name": "P2", "ams": [ams(3)]},
            {"id": 3, "name": "P3", "ams": []},
        ]
        self.spools = [
            spool(10, "Spool Ten"),
            spool(7, "Spool Seven"),
            spool(42, "Spool FortyTwo"),
            spool(44, "Spool FortyFour"),
        ]
        self.locations = [
            {"id": 5, "name": "Shelf-Five", "code": "SHELF-5"},
            {"id": 9, "name": "Bin-Nine", "code": "BIN-9"},
            {"id": 6, "name": "Loc-Six", "code": "LOC-6"},
        ]
        self._next = 100
        self.create_calls = 0

    def state(self):
        return {"printers": self.printers, "spools": self.spools, "locations": self.locations}

    def create_spool(self, data):
        self.create_calls += 1
        sid = self._next
        self._next += 1
        self.spools.append(
            {"id": sid, "name": data["name"], "material": data["material"], "color": data["color"], "weight": data["weight"], "location": None, "printer": None, "amsId": None, "slot": None}
        )
        return sid

    def assign(self, data):
        for spool in self.spools:
            if spool["id"] == data["spoolId"]:
                spool["assignment"] = {k: v for k, v in data.items() if k != "spoolId"}
                return
        raise ValueError("spool not found")

    def thumbnail(self, printer_id):
        if printer_id == 1:
            return b"FAKEIMAGE", "image/png"
        raise KeyError(printer_id)


class PlacementCleanupLive(FakeLive):
    """A backend whose ``assign`` always reports a partial placement."""

    def assign(self, data):
        raise bambuddy.PlacementCleanupError("partial placement")


class RackLive(FakeLive):
    """A backend whose printer 1 is an H3C rack.

    The rack AMS 3H unit (32) carries nine slots and the synthetic external unit
    (255) only advertises the active bypass ports (slots 1 and 5). A stale write
    to an inactive bypass port must be rejected by the facade validation.
    """

    def __init__(self):
        super().__init__()
        self.printers[0] = {
            "id": 1,
            "name": "H3C",
            "model": "H3C",
            "ams": [
                {
                    "id": 32,
                    "name": "AMS 3H",
                    "layout": "rack-3h",
                    "slots": [{"slot": i, "position": None, "spoolId": None, "name": None} for i in range(9)],
                },
                {
                    "id": 255,
                    "name": "External",
                    "layout": "external",
                    "slots": [
                        {"slot": 1, "position": 1, "exists": True, "name": "TPU", "color": None, "spoolId": None},
                        {"slot": 5, "position": 6, "exists": True, "name": "PETG", "color": None, "spoolId": None},
                    ],
                },
            ],
        }


class FacadeTestCase(unittest.TestCase):
    def setUp(self):
        self._saved_env = dict(os.environ)
        self.addCleanup(self._restore_env)
        os.environ.pop("KIOSK_DEMO", None)
        os.environ["LABEL_AGENT_URL"] = "http://label.local"
        os.environ["LABEL_AGENT_TOKEN"] = "tok-123"
        os.environ.pop("LABEL_AGENT_TIMEOUT", None)
        os.environ.pop("LABEL_AGENT_PRINT_LIMIT", None)
        app_mod.reset_live()
        app_mod._LIVE_INSTANCE = FakeLive()
        app_mod._IDEMPOTENCY_CACHE.clear()
        self.client = app_mod.app.test_client()

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self._saved_env)

    def _make_demo(self):
        os.environ["KIOSK_DEMO"] = "1"
        os.environ.pop("LABEL_AGENT_URL", None)
        os.environ.pop("LABEL_AGENT_TOKEN", None)
        app_mod.reset_live()
        app_mod._LIVE_INSTANCE = demo.Live()
        return app_mod._LIVE_INSTANCE

    def _no_backend(self):
        # Force the facade to attempt importing the real bambuddy module.
        sys.modules.pop("bambuddy", None)
        app_mod.reset_live()
        app_mod._LIVE_INSTANCE = None

    def _post_json(self, path, payload, headers=None):
        h = {"Content-Type": "application/json"}
        if headers:
            h.update(headers)
        return self.client.post(path, data=json.dumps(payload), headers=h)


# --------------------------------------------------------------------------- #
# Static app                                                                  #
# --------------------------------------------------------------------------- #


class StaticTest(FacadeTestCase):
    def test_index_served(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/html", resp.content_type)
        resp.close()

    def test_assets_served(self):
        for path in ("/app.js", "/scan.js", "/style.css", "/demo-h3c.svg", "/demo-a1.svg"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertTrue(len(resp.data) > 0, path)
            resp.close()


# --------------------------------------------------------------------------- #
# Health                                                                       #
# --------------------------------------------------------------------------- #


class HealthTest(FacadeTestCase):
    def test_health_ok_no_secrets_or_urls(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"ok": True})
        body = resp.get_data(as_text=True)
        self.assertNotIn("tok-123", body)
        self.assertNotIn("label.local", body)
        self.assertNotIn("bambuddy", body)
        resp.close()

    def test_health_works_with_demo_backend(self):
        self._make_demo()
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"ok": True})
        resp.close()


# --------------------------------------------------------------------------- #
# State                                                                       #
# --------------------------------------------------------------------------- #


class StateTest(FacadeTestCase):
    def test_state_demo_false_for_real_backend(self):
        resp = self.client.get("/api/state")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("printers", data)
        self.assertIn("spools", data)
        self.assertIn("locations", data)
        self.assertIs(data["demo"], False)

    def test_state_demo_true_with_demo_backend(self):
        self._make_demo()
        resp = self.client.get("/api/state")
        self.assertEqual(resp.status_code, 200)
        self.assertIs(resp.get_json()["demo"], True)
        names = [p["name"] for p in resp.get_json()["printers"]]
        self.assertIn("H3C Demo", names)
        self.assertIn("A1 Demo", names)

    def test_no_auto_fallback_when_backend_unavailable(self):
        # Without KIOSK_DEMO the facade must use the real bambuddy backend (no
        # silent fallback to demo); an unreachable/misconfigured backend yields
        # a sanitised 500 rather than demo data.
        self._no_backend()
        resp = self.client.get("/api/state")
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.get_json()["error"], "backend error")


# --------------------------------------------------------------------------- #
# Create spool                                                                #
# --------------------------------------------------------------------------- #


class CreateSpoolTest(FacadeTestCase):
    def test_create_spool_ok(self):
        resp = self._post_json("/api/spools", {"name": "ABS - Blue", "material": "ABS", "color": "Blue", "weight": 500})
        self.assertEqual(resp.status_code, 201)
        self.assertIsInstance(resp.get_json()["id"], int)
        self.assertGreater(resp.get_json()["id"], 0)

    def test_rejects_non_json_content_type(self):
        resp = self.client.post("/api/spools", data=json.dumps({"name": "x", "material": "m", "color": "c", "weight": 1}), content_type="text/plain")
        self.assertEqual(resp.status_code, 415)
        self.assertIn("error", resp.get_json())

    def test_rejects_extra_fields(self):
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c", "weight": 1, "bogus": 2})
        self.assertEqual(resp.status_code, 400)

    def test_rejects_missing_field(self):
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c"})
        self.assertEqual(resp.status_code, 400)

    def test_rejects_empty_name(self):
        resp = self._post_json("/api/spools", {"name": "   ", "material": "m", "color": "c", "weight": 1})
        self.assertEqual(resp.status_code, 400)

    def test_rejects_bad_weight(self):
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c", "weight": 0})
        self.assertEqual(resp.status_code, 400)
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c", "weight": "heavy"})
        self.assertEqual(resp.status_code, 400)

    def test_weight_requires_positive_whole_grams(self):
        url = "/api/spools"
        base = {"name": "x", "material": "m", "color": "c"}
        ok = {"weight": 1}
        # accepted: integral float and a reasonably large value
        resp = self._post_json(url, {**base, "weight": 1.0})
        self.assertEqual(resp.status_code, 201)
        resp = self._post_json(url, {**base, "weight": 100})
        self.assertEqual(resp.status_code, 201)
        # rejected: fractional, zero, negative, bool, NaN, inf, out-of-range, huge
        for bad in (0.5, 1.5, 0, -5, True, float("nan"), float("inf"), 100001, 1e300):
            with self.subTest(weight=bad):
                resp = self._post_json(url, {**base, "weight": bad})
                self.assertEqual(resp.status_code, 400, f"weight {bad!r}")

    def test_rejects_name_too_long(self):
        resp = self._post_json("/api/spools", {"name": "a" * 201, "material": "m", "color": "c", "weight": 1})
        self.assertEqual(resp.status_code, 400)

    def test_create_spool_accepts_optional_brand_and_color_name(self):
        resp = self._post_json(
            "/api/spools",
            {"name": "X", "material": "PLA", "color": "Red", "weight": 1000, "brand": "Bambu Lab", "colorName": "Jade White"},
        )
        self.assertEqual(resp.status_code, 201)
        self.assertIsInstance(resp.get_json()["id"], int)

    def test_create_spool_forwards_brand_and_color_name_to_backend(self):
        live = app_mod._LIVE_INSTANCE
        with mock.patch.object(live, "create_spool", wraps=live.create_spool) as create:
            resp = self._post_json(
                "/api/spools",
                {"name": "X", "material": "PLA", "color": "Red", "weight": 1000, "brand": "Bambu Lab", "colorName": "Jade White"},
            )
        self.assertEqual(resp.status_code, 201)
        create.assert_called_once()
        sent = create.call_args[0][0]
        self.assertEqual(sent["brand"], "Bambu Lab")
        self.assertEqual(sent["colorName"], "Jade White")
        self.assertEqual(sent["name"], "X")
        self.assertEqual(sent["material"], "PLA")
        self.assertEqual(sent["weight"], 1000)

    def test_create_spool_omits_brand_and_color_name_when_absent(self):
        live = app_mod._LIVE_INSTANCE
        with mock.patch.object(live, "create_spool", wraps=live.create_spool) as create:
            resp = self._post_json("/api/spools", {"name": "X", "material": "PLA", "color": "Red", "weight": 1})
        self.assertEqual(resp.status_code, 201)
        create.assert_called_once()
        sent = create.call_args[0][0]
        self.assertNotIn("brand", sent)
        self.assertNotIn("colorName", sent)

    def test_rejects_non_string_brand(self):
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c", "weight": 1, "brand": 7})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("brand", resp.get_json()["error"])

    def test_rejects_blank_brand(self):
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c", "weight": 1, "brand": "   "})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("brand", resp.get_json()["error"])

    def test_rejects_too_long_brand(self):
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c", "weight": 1, "brand": "a" * 65})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("brand", resp.get_json()["error"])

    def test_rejects_non_string_color_name(self):
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c", "weight": 1, "colorName": ["Jade"]})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("colorName", resp.get_json()["error"])

    def test_rejects_too_long_color_name(self):
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c", "weight": 1, "colorName": "c" * 65})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("colorName", resp.get_json()["error"])

    def test_brand_and_color_name_are_trimmed(self):
        live = app_mod._LIVE_INSTANCE
        with mock.patch.object(live, "create_spool", wraps=live.create_spool) as create:
            resp = self._post_json(
                "/api/spools",
                {"name": "x", "material": "m", "color": "c", "weight": 1, "brand": "  Bambu  ", "colorName": "  Jade  "},
            )
        self.assertEqual(resp.status_code, 201)
        sent = create.call_args[0][0]
        self.assertEqual(sent["brand"], "Bambu")
        self.assertEqual(sent["colorName"], "Jade")

    def test_demo_stores_supplied_brand_and_color_name(self):
        live = self._make_demo()
        resp = self._post_json(
            "/api/spools",
            {"name": "X", "material": "PLA", "color": "#1f1f1f", "weight": 1000, "brand": "Bambu Lab", "colorName": "Jade White"},
        )
        self.assertEqual(resp.status_code, 201)
        created = live._spools[-1]
        self.assertEqual(created["brand"], "Bambu Lab")
        self.assertEqual(created["colorName"], "Jade White")


# --------------------------------------------------------------------------- #
# Assign                                                                      #
# --------------------------------------------------------------------------- #


class AssignTest(FacadeTestCase):
    def test_assign_to_location(self):
        resp = self._post_json("/api/assign", {"spoolId": 10, "locationId": 5})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["ok"], True)
        self.assertEqual(app_mod._LIVE_INSTANCE.spools[0]["assignment"], {"locationId": 5})

    def test_assign_to_printer_slot(self):
        resp = self._post_json("/api/assign", {"spoolId": 10, "printerId": 1, "amsId": 0, "slot": 2})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(app_mod._LIVE_INSTANCE.spools[0]["assignment"], {"printerId": 1, "amsId": 0, "slot": 2})

    def test_rejects_both_shapes(self):
        resp = self._post_json("/api/assign", {"spoolId": 10, "locationId": 5, "printerId": 1, "amsId": 0, "slot": 0})
        self.assertEqual(resp.status_code, 400)

    def test_rejects_neither_shape(self):
        resp = self._post_json("/api/assign", {"spoolId": 10})
        self.assertEqual(resp.status_code, 400)

    def test_rejects_partial_printer_shape(self):
        resp = self._post_json("/api/assign", {"spoolId": 10, "printerId": 1, "amsId": 0})
        self.assertEqual(resp.status_code, 400)

    def test_rejects_unknown_spool(self):
        resp = self._post_json("/api/assign", {"spoolId": 999, "locationId": 5})
        self.assertEqual(resp.status_code, 404)

    def test_rejects_unknown_location(self):
        resp = self._post_json("/api/assign", {"spoolId": 10, "locationId": 999})
        self.assertEqual(resp.status_code, 404)

    def test_rejects_unknown_printer(self):
        resp = self._post_json("/api/assign", {"spoolId": 10, "printerId": 999, "amsId": 0, "slot": 0})
        self.assertEqual(resp.status_code, 404)

    def test_rejects_float_spool_id(self):
        resp = self._post_json("/api/assign", {"spoolId": 10.5, "locationId": 5})
        self.assertEqual(resp.status_code, 400)

    def test_rejects_extra_field(self):
        resp = self._post_json("/api/assign", {"spoolId": 10, "locationId": 5, "extra": 1})
        self.assertEqual(resp.status_code, 400)

    def test_assign_to_slot_zero_zero(self):
        # A zero AMS id and zero slot are valid targets, not "absent".
        resp = self._post_json("/api/assign", {"spoolId": 10, "printerId": 1, "amsId": 0, "slot": 0})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(app_mod._LIVE_INSTANCE.spools[0]["assignment"], {"printerId": 1, "amsId": 0, "slot": 0})

    def test_rejects_unknown_ams_no_write(self):
        resp = self._post_json("/api/assign", {"spoolId": 10, "printerId": 1, "amsId": 9, "slot": 0})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["error"], "AMS not found on printer")
        self.assertNotIn("assignment", app_mod._LIVE_INSTANCE.spools[0])

    def test_rejects_unknown_slot_no_write(self):
        resp = self._post_json("/api/assign", {"spoolId": 10, "printerId": 1, "amsId": 0, "slot": 9})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["error"], "slot not found on printer")
        self.assertNotIn("assignment", app_mod._LIVE_INSTANCE.spools[0])

    def test_rejects_unknown_ams_on_printer_with_no_ams(self):
        resp = self._post_json("/api/assign", {"spoolId": 10, "printerId": 3, "amsId": 0, "slot": 0})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["error"], "AMS not found on printer")
        self.assertNotIn("assignment", app_mod._LIVE_INSTANCE.spools[0])

    def test_rack_external_rejects_inactive_bypass_port(self):
        # The external unit only advertises the active bypass ports (slots 1 and
        # 5). A stale write to an inactive bypass port (slot 3, which the frontend
        # would render as a rack cell) must be rejected by the facade even though
        # both the rack AMS 3H and external units exist.
        app_mod._LIVE_INSTANCE = RackLive()
        resp = self._post_json("/api/assign", {"spoolId": 10, "printerId": 1, "amsId": 255, "slot": 3})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["error"], "slot not found on printer")
        self.assertNotIn("assignment", app_mod._LIVE_INSTANCE.spools[0])

    def test_rack_external_accepts_active_bypass_port(self):
        app_mod._LIVE_INSTANCE = RackLive()
        resp = self._post_json("/api/assign", {"spoolId": 10, "printerId": 1, "amsId": 255, "slot": 5})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            app_mod._LIVE_INSTANCE.spools[0]["assignment"],
            {"printerId": 1, "amsId": 255, "slot": 5},
        )

    def test_placement_cleanup_error_conflict(self):
        app_mod._LIVE_INSTANCE = PlacementCleanupLive()
        resp = self._post_json("/api/assign", {"spoolId": 10, "printerId": 1, "amsId": 0, "slot": 0})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(
            resp.get_json()["error"],
            "Placement partially applied. Check the spool in Bambuddy before retrying.",
        )

    def test_generic_assign_error_still_500(self):
        class BoomLive(FakeLive):
            def assign(self, data):
                raise RuntimeError("boom")

        app_mod._LIVE_INSTANCE = BoomLive()
        resp = self._post_json("/api/assign", {"spoolId": 10, "printerId": 1, "amsId": 0, "slot": 0})
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.get_json()["error"], "assign failed")
        self.assertNotIn("boom", resp.get_data(as_text=True))


# --------------------------------------------------------------------------- #
# Thumbnails                                                                  #
# --------------------------------------------------------------------------- #


class ThumbnailTest(FacadeTestCase):
    def test_thumbnail_real(self):
        resp = self.client.get("/api/printers/1/thumbnail")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, b"FAKEIMAGE")
        self.assertEqual(resp.mimetype, "image/png")

    def test_thumbnail_unknown(self):
        resp = self.client.get("/api/printers/999/thumbnail")
        self.assertEqual(resp.status_code, 404)

    def test_demo_thumbnail_svg(self):
        self._make_demo()
        resp = self.client.get("/api/printers/1/thumbnail")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "image/svg+xml")
        self.assertIn(b"<svg", resp.data)


# --------------------------------------------------------------------------- #
# Idempotency for create spool                                                 #
# --------------------------------------------------------------------------- #


class IdempotencyTest(FacadeTestCase):
    def test_duplicate_create_sends_one_upstream_mutation(self):
        body = {"name": "TPU - Black", "material": "TPU", "color": "Black", "weight": 600}
        headers = {"Idempotency-Key": "dup-key"}
        first = self._post_json("/api/spools", body, headers)
        second = self._post_json("/api/spools", body, headers)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(first.get_json()["id"], second.get_json()["id"])
        self.assertEqual(app_mod._LIVE_INSTANCE.create_calls, 1)

    def test_same_key_different_payload_rejected(self):
        headers = {"Idempotency-Key": "mix-key"}
        self.assertEqual(self._post_json("/api/spools", {"name": "a", "material": "m", "color": "c", "weight": 1}, headers).status_code, 201)
        resp = self._post_json("/api/spools", {"name": "b", "material": "m", "color": "c", "weight": 1}, headers)
        self.assertEqual(resp.status_code, 409)
        self.assertIn("error", resp.get_json())

    def test_idempotency_hash_differs_with_brand(self):
        base = {"name": "a", "material": "m", "color": "c", "weight": 1}
        self.assertNotEqual(
            app_mod._request_hash({**base, "brand": "One"}),
            app_mod._request_hash({**base, "brand": "Two"}),
        )
        self.assertNotEqual(
            app_mod._request_hash({**base, "colorName": "Jade"}),
            app_mod._request_hash({**base, "colorName": "Azure"}),
        )

    def test_same_key_different_brand_conflicts(self):
        headers = {"Idempotency-Key": "brand-key"}
        base = {"name": "a", "material": "m", "color": "c", "weight": 1}
        self.assertEqual(self._post_json("/api/spools", {**base, "brand": "One"}, headers).status_code, 201)
        resp = self._post_json("/api/spools", {**base, "brand": "Two"}, headers)
        self.assertEqual(resp.status_code, 409)
        self.assertIn("error", resp.get_json())

    def test_ambiguous_pending_attempt_rejected(self):
        key = "pending-key"
        payload = {"name": "n", "material": "m", "color": "c", "weight": 1}
        req_hash = app_mod._request_hash(payload)
        app_mod._IDEMPOTENCY_CACHE[key] = {"hash": req_hash, "status": "pending", "result": None, "created": time.time()}
        resp = self._post_json("/api/spools", payload, {"Idempotency-Key": key})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("error", resp.get_json())

    def test_replay_after_completion_exact_original_success(self):
        headers = {"Idempotency-Key": "replay-key"}
        body = {"name": "HIPS - Grey", "material": "HIPS", "color": "Grey", "weight": 700}
        first = self._post_json("/api/spools", body, headers)
        self.assertEqual(first.status_code, 201)
        first_id = first.get_json()["id"]
        second = self._post_json("/api/spools", body, headers)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(second.get_json()["id"], first_id)
        self.assertEqual(app_mod._LIVE_INSTANCE.create_calls, 1)


# --------------------------------------------------------------------------- #
# Labels                                                                      #
# --------------------------------------------------------------------------- #


class LabelTest(FacadeTestCase):
    def test_label_spool_calls_agent_with_resolved_name(self):
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(200)
            resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json()["ok"], True)
            post.assert_called_once()
            args, kwargs = post.call_args
            self.assertEqual(args[0], "http://label.local/print")
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer tok-123")
            self.assertEqual(kwargs["json"]["name"], "Spool Ten")
            self.assertIs(kwargs["allow_redirects"], False)

    def _set_spools(self, spools):
        app_mod._LIVE_INSTANCE.spools = spools

    def test_label_spool_forwards_brand_material_color(self):
        # A spool carrying brand, material and colorName forwards all three to the
        # label agent; the colour sent is the colorName, not the raw hex.
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(200)
            self._set_spools([{
                "id": 10, "name": "Spool Ten", "brand": "Bambu Lab",
                "material": "PLA", "color": "#FFFFFF", "colorName": "Jade White",
            }])
            resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(post.call_args[1]["json"], {
                "kind": "spool", "id": 10, "name": "Spool Ten",
                "brand": "Bambu Lab", "material": "PLA", "color": "Jade White",
            })

    def test_label_spool_color_falls_back_to_nonhex_word(self):
        # Without a colorName, a non-hex colour word is forwarded as the colour.
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(200)
            self._set_spools([{
                "id": 10, "name": "Spool Ten", "brand": None,
                "material": "PLA", "color": "Red", "colorName": None,
            }])
            resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(post.call_args[1]["json"], {
                "kind": "spool", "id": 10, "name": "Spool Ten",
                "material": "PLA", "color": "Red",
            })

    def test_label_spool_omits_hex_only_color_and_empty_fields(self):
        # A hex colour with no colorName is not forwarded, and absent/blank
        # brand/material are simply omitted from the payload.
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(200)
            self._set_spools([{
                "id": 10, "name": "Spool Ten", "brand": None,
                "material": "", "color": "#1F1F1FFF", "colorName": None,
            }])
            resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(post.call_args[1]["json"], {
                "kind": "spool", "id": 10, "name": "Spool Ten",
            })

    def test_label_location_sends_only_legacy_fields(self):
        # Location requests must be byte-identical to the legacy payload: only
        # kind, id and name, with none of the spool-only fields.
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(200)
            resp = self._post_json("/api/labels", {"kind": "location", "id": 5})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(post.call_args[1]["json"], {
                "kind": "location", "id": 5, "name": "Shelf-Five",
            })

    def test_label_location_resolves_name(self):
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(200)
            resp = self._post_json("/api/labels", {"kind": "location", "id": 5})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(post.call_args[1]["json"]["name"], "Shelf-Five")

    def test_label_unknown_id(self):
        with mock.patch("app.requests.post") as post:
            resp = self._post_json("/api/labels", {"kind": "spool", "id": 999})
            self.assertEqual(resp.status_code, 404)
            post.assert_not_called()

    def test_label_bad_kind(self):
        with mock.patch("app.requests.post") as post:
            resp = self._post_json("/api/labels", {"kind": "printer", "id": 1})
            self.assertEqual(resp.status_code, 400)
            post.assert_not_called()

    def test_label_missing_id(self):
        with mock.patch("app.requests.post") as post:
            resp = self._post_json("/api/labels", {"kind": "spool"})
            self.assertEqual(resp.status_code, 400)
            post.assert_not_called()

    def test_demo_simulates_label_without_agent(self):
        self._make_demo()
        with mock.patch("app.requests.post") as post:
            resp = self._post_json("/api/labels", {"kind": "spool", "id": 1})
            self.assertEqual(resp.status_code, 200)
            self.assertIs(resp.get_json()["demo"], True)
            post.assert_not_called()

    def test_upstream_error_sanitised(self):
        # The agent returns a 500 (unmapped) with an opaque body; client sees only
        # our fixed message, never the agent's raw body.
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(500)
            resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
            self.assertEqual(resp.status_code, 502)
            self.assertEqual(resp.get_json()["error"], "Label service error.")
            self.assertNotIn("500", resp.get_data(as_text=True))

    def test_label_agent_status_mapping(self):
        # Each non-2xx agent status maps to exactly the fixed (status, message)
        # pair; the agent's raw body is never passed through to the client.
        cases = [
            (409, 409, "Printer is busy with another label. Try again in a moment."),
            (502, 502, "Printer did not respond. Check that it is on and has labels loaded."),
            (504, 504, "Printer timed out. Check whether a label came out before retrying."),
            (401, 502, "Label service rejected the kiosk's token. Check LABEL_AGENT_TOKEN."),
            (400, 502, "Label service rejected the request."),
            (413, 502, "Label service rejected the request."),
        ]
        for agent_status, expected_status, expected_message in cases:
            with self.subTest(agent_status=agent_status):
                with mock.patch("app.requests.post") as post:
                    post.return_value = StubResponse(agent_status)
                    resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
                    self.assertEqual(resp.status_code, expected_status)
                    self.assertEqual(resp.get_json()["error"], expected_message)

    def test_label_agent_token_rejected_maps_to_502(self):
        # Agent 401 (bad token) is a kiosk-side failure, not a client error, so it
        # is surfaced as 502 with a message pointing at LABEL_AGENT_TOKEN.
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(401)
            resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
            self.assertEqual(resp.status_code, 502)
            self.assertIn("LABEL_AGENT_TOKEN", resp.get_json()["error"])

    def test_label_agent_connection_error_maps_to_502(self):
        # A refused/unreachable label service (requests.ConnectionError) maps to
        # 502 "Label service is not running." and logs a line without the token.
        with mock.patch("app.requests.post", side_effect=requests.exceptions.ConnectionError("refused")):
            with self.assertLogs("bambuddy_kiosk", level="ERROR") as logs:
                resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.get_json()["error"], "Label service is not running.")
        self.assertTrue(any("unreachable" in record for record in logs.output))
        for record in logs.output:
            self.assertNotIn("tok-123", record)

    def test_label_agent_timeout_maps_to_504(self):
        # A requests timeout (the service never answered) maps to 504 with the
        # same timeout message and logs a line without the token.
        with mock.patch("app.requests.post", side_effect=requests.exceptions.Timeout("timed out")):
            with self.assertLogs("bambuddy_kiosk", level="ERROR") as logs:
                resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
        self.assertEqual(resp.status_code, 504)
        self.assertEqual(
            resp.get_json()["error"],
            "Printer timed out. Check whether a label came out before retrying.",
        )
        self.assertTrue(any("printer_timeout" in record for record in logs.output))
        for record in logs.output:
            self.assertNotIn("tok-123", record)

    def test_label_agent_failure_logged_without_token(self):
        # Every label-agent failure emits one ERROR line on the kiosk logger that
        # carries the status + category and never leaks the token.
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(502)
            with self.assertLogs("bambuddy_kiosk", level="ERROR") as logs:
                resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.get_json()["error"], "Printer did not respond. Check that it is on and has labels loaded.")
        self.assertTrue(any("printer_unresponsive" in record for record in logs.output))
        for record in logs.output:
            self.assertNotIn("tok-123", record)

    def test_redirect_not_followed_and_rejected(self):
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(302)
            resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
            self.assertEqual(resp.status_code, 502)
            self.assertEqual(post.call_args[1]["allow_redirects"], False)

    def test_label_timeout_strictly_above_print_limit(self):
        os.environ["LABEL_AGENT_TIMEOUT"] = "5"
        os.environ["LABEL_AGENT_PRINT_LIMIT"] = "60"
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(200)
            resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
            self.assertEqual(resp.status_code, 200)
            self.assertGreater(post.call_args[1]["timeout"], 60)

    def test_token_not_leaked_in_response(self):
        with mock.patch("app.requests.post") as post:
            post.return_value = StubResponse(200)
            resp = self._post_json("/api/labels", {"kind": "spool", "id": 10})
            body = resp.get_data(as_text=True)
            self.assertNotIn("tok-123", body)

    def test_label_requires_json(self):
        resp = self.client.post("/api/labels", data=json.dumps({"kind": "spool", "id": 10}), content_type="text/plain")
        self.assertEqual(resp.status_code, 415)


# --------------------------------------------------------------------------- #
# Scan                                                                        #
# --------------------------------------------------------------------------- #


class ScanTest(FacadeTestCase):
    def _scan_post(self, code):
        return self._post_json("/api/scan", {"code": code})

    def _scan_get(self, code):
        return self.client.get("/api/scan", query_string={"code": code})

    def test_kiosk_spool(self):
        resp = self._scan_post("bambuddy-kiosk:spool:42")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"kind": "spool", "id": 42})

    def test_kiosk_printer(self):
        resp = self._scan_post("bambuddy-kiosk:printer:3")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"kind": "printer", "id": 3})

    def test_kiosk_location(self):
        resp = self._scan_post("bambuddy-kiosk:location:9")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"kind": "location", "id": 9})

    def test_kiosk_ams(self):
        resp = self._scan_post("bambuddy-kiosk:ams:1:0")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"kind": "ams", "id": 0, "printerId": 1, "amsId": 0})

    def test_native_bare_numeric_spool(self):
        resp = self._scan_post("42")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"kind": "spool", "id": 42})

    def test_native_query_fragment_spool(self):
        for code in ("?spool=7", "spool=7"):
            resp = self._scan_post(code)
            self.assertEqual(resp.status_code, 200, code)
            self.assertEqual(resp.get_json(), {"kind": "spool", "id": 7})

    def test_native_inventory_deeplink_spool(self):
        resp = self._scan_post("https://bambuddy.local/inventory?spool=44")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"kind": "spool", "id": 44})

    def test_native_spoolman_scheme_rejected(self):
        # A Spoolman-only scheme is not a native Bambuddy id: the ids it carries
        # need not exist here, so it is reported as an unknown label.
        resp = self._scan_post("web+spoolman:s-5")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["error"], "unknown label")

    def test_native_spoolman_path_rejected(self):
        resp = self._scan_post("https://x.local/spool/show/8")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["error"], "unknown label")

    def test_native_location_path(self):
        resp = self._scan_post("https://bambuddy.local/inventory/locations/6")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"kind": "location", "id": 6})

    def test_native_ams_path(self):
        resp = self._scan_post("https://bambuddy.local/printers/2/ams/3")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"kind": "ams", "id": 3, "printerId": 2, "amsId": 3})

    def test_native_ams_query(self):
        resp = self._scan_post("?printer=1&ams=2")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"kind": "ams", "id": 2, "printerId": 1, "amsId": 2})

    def test_custom_identifier_resolved_via_state(self):
        resp = self._scan_post("bambuddy-kiosk:location:Shelf-Five")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"kind": "location", "id": 5})

    def test_custom_identifier_not_found_rejected(self):
        resp = self._scan_post("bambuddy-kiosk:location:No-Such-Bin")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["error"], "unknown label")

    def test_config_secret_rejected(self):
        code = "bambuddy://config?v=1&url=http%3A%2F%2Fhost&key=SECRETTOKEN"
        resp = self._scan_post(code)
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.get_json()["error"], "unknown label")
        self.assertNotIn("SECRETTOKEN", resp.get_data(as_text=True))

    def test_arbitrary_url_rejected(self):
        resp = self._scan_post("https://example.com/whatever")
        self.assertEqual(resp.status_code, 404)

    def test_native_inventory_location_id_deeplink(self):
        for code in ("https://bambuddy.local/inventory?location_id=5",
                     "?location_id=9",
                     "inventory?location_id=6"):
            resp = self._scan_post(code)
            self.assertEqual(resp.status_code, 200, code)
            self.assertEqual(resp.get_json()["kind"], "location", code)
            self.assertEqual(resp.get_json()["id"], int(code.rsplit("location_id=", 1)[-1]), code)

    def test_numeric_id_must_exist_in_state(self):
        for code in ("bambuddy-kiosk:spool:999",
                     "bambuddy-kiosk:printer:99",
                     "bambuddy-kiosk:location:99",
                     "999"):
            resp = self._scan_post(code)
            self.assertEqual(resp.status_code, 404, code)
            self.assertEqual(resp.get_json()["error"], "unknown label", code)

    def test_ams_unit_must_exist_on_printer(self):
        for code in ("bambuddy-kiosk:ams:1:9",
                     "bambuddy-kiosk:ams:99:0",
                     "https://bambuddy.local/printers/1/ams/9",
                     "?printer=1&ams=9"):
            resp = self._scan_post(code)
            self.assertEqual(resp.status_code, 404, code)
            self.assertEqual(resp.get_json()["error"], "unknown label", code)

    def test_zero_spool_id_rejected(self):
        resp = self._scan_post("bambuddy-kiosk:spool:0")
        self.assertEqual(resp.status_code, 404)

    def test_zero_printer_id_ams_rejected(self):
        resp = self._scan_post("bambuddy-kiosk:ams:0:2")
        self.assertEqual(resp.status_code, 404)

    def test_missing_code_400(self):
        resp = self.client.get("/api/scan")
        self.assertEqual(resp.status_code, 400)

    def test_get_compatibility(self):
        resp = self._scan_get("bambuddy-kiosk:spool:42")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"kind": "spool", "id": 42})

    def test_scan_post_requires_json(self):
        resp = self.client.post("/api/scan", data=json.dumps({"code": "42"}), content_type="text/plain")
        self.assertEqual(resp.status_code, 415)

    def test_scan_error_never_echoes_payload(self):
        code = "bambuddy://config?v=1&url=u&key=PRIVATEKEY"
        resp = self._scan_post(code)
        self.assertNotIn("PRIVATEKEY", resp.get_data(as_text=True))
        self.assertNotIn("config", resp.get_data(as_text=True).lower())

    def test_scan_with_cross_origin_post_is_allowed(self):
        # POSTing a scan is a read; cross-origin browsers must not be blocked.
        resp = self._post_json("/api/scan", {"code": "bambuddy-kiosk:spool:42"}, {"Origin": "http://evil"})
        self.assertEqual(resp.status_code, 200)


# --------------------------------------------------------------------------- #
# Cross-origin / CSRF for mutations                                           #
# --------------------------------------------------------------------------- #


class OriginTest(FacadeTestCase):
    def test_cross_origin_post_rejected(self):
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c", "weight": 1}, {"Origin": "http://evil"})
        self.assertEqual(resp.status_code, 403)
        self.assertIn("error", resp.get_json())

    def test_same_origin_post_allowed(self):
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c", "weight": 1}, {"Origin": "http://localhost"})
        self.assertEqual(resp.status_code, 201)

    def test_no_origin_post_allowed(self):
        resp = self._post_json("/api/spools", {"name": "x", "material": "m", "color": "c", "weight": 1})
        self.assertEqual(resp.status_code, 201)

    def test_cross_origin_assign_rejected(self):
        resp = self._post_json("/api/assign", {"spoolId": 10, "locationId": 5}, {"Origin": "http://evil"})
        self.assertEqual(resp.status_code, 403)

    def test_cross_origin_label_rejected(self):
        resp = self._post_json("/api/labels", {"kind": "spool", "id": 10}, {"Origin": "http://evil"})
        self.assertEqual(resp.status_code, 403)


# --------------------------------------------------------------------------- #
# Demo mutation persistence                                                    #
# --------------------------------------------------------------------------- #


class DemoPersistenceTest(FacadeTestCase):
    def test_create_persists_across_requests(self):
        self._make_demo()
        resp = self._post_json("/api/spools", {"name": "Demo - Purple", "material": "PLA", "color": "Purple", "weight": 500})
        self.assertEqual(resp.status_code, 201)
        new_id = resp.get_json()["id"]
        state = self.client.get("/api/state").get_json()
        ids = [s["id"] for s in state["spools"]]
        self.assertIn(new_id, ids)
        self.assertTrue(any(s["id"] == new_id and s["name"] == "Demo - Purple" for s in state["spools"]))

    def test_assign_updates_slot_and_spool(self):
        self._make_demo()
        resp = self._post_json("/api/assign", {"spoolId": 1, "printerId": 1, "amsId": 32, "slot": 3})
        self.assertEqual(resp.status_code, 200)
        state = self.client.get("/api/state").get_json()
        h3c = next(p for p in state["printers"] if p["id"] == 1)
        ams = next(a for a in h3c["ams"] if a["id"] == 32)
        occupied = [s["spoolId"] for s in ams["slots"] if s["spoolId"] == 1]
        self.assertEqual(occupied, [1])
        spool = next(s for s in state["spools"] if s["id"] == 1)
        self.assertEqual(spool["printer"], 1)
        self.assertEqual(spool["amsId"], 32)
        self.assertEqual(spool["slot"], 3)

    def test_assign_external_forwards_slot_two(self):
        # "Ext-9" (physical position 9) is the external bypass with assignment
        # slot index 2. Assigning to it forwards the assignment slot, never the
        # physical position, so the spool lands on slot 2 of the external unit.
        self._make_demo()
        resp = self._post_json("/api/assign", {"spoolId": 1, "printerId": 1, "amsId": 255, "slot": 2})
        self.assertEqual(resp.status_code, 200)
        state = self.client.get("/api/state").get_json()
        h3c = next(p for p in state["printers"] if p["id"] == 1)
        ext = next(a for a in h3c["ams"] if a["id"] == 255)
        occupied = [s["spoolId"] for s in ext["slots"] if s["spoolId"] == 1]
        self.assertEqual(occupied, [1])
        spool = next(s for s in state["spools"] if s["id"] == 1)
        self.assertEqual(spool["printer"], 1)
        self.assertEqual(spool["amsId"], 255)
        self.assertEqual(spool["slot"], 2)

    def test_assign_to_location_updates_spool(self):
        self._make_demo()
        resp = self._post_json("/api/assign", {"spoolId": 2, "locationId": 2})
        self.assertEqual(resp.status_code, 200)
        state = self.client.get("/api/state").get_json()
        spool = next(s for s in state["spools"] if s["id"] == 2)
        self.assertEqual(spool["location"], 2)

    def test_demo_state_has_ams_slots(self):
        self._make_demo()
        state = self.client.get("/api/state").get_json()
        for printer in state["printers"]:
            self.assertIn("ams", printer)
            for ams in printer["ams"]:
                self.assertIn("slots", ams)

    def test_demo_thumbnail_svg_files(self):
        self._make_demo()
        for printer_id in (1, 2):
            resp = self.client.get(f"/api/printers/{printer_id}/thumbnail")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.mimetype, "image/svg+xml")


# --------------------------------------------------------------------------- #
# System actions                                                               #
# --------------------------------------------------------------------------- #


class SystemActionsTest(FacadeTestCase):
    ACTIONS = ("poweroff", "reboot", "app-stop", "app-restart")

    def _enable(self, loopback=True):
        os.environ["KIOSK_SYSTEM_ACTIONS"] = "1"
        return {"REMOTE_ADDR": "127.0.0.1" if loopback else "192.0.2.10"}

    def _post_action(self, action, environ=None):
        return self.client.post(
            f"/api/system/{action}",
            data="{}",
            content_type="application/json",
            environ_base=environ or {},
        )

    def test_capabilities_flag_off(self):
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.get_json(),
            {"actions": False, "display": False, "displayIdleMinutes": 15},
        )

    def test_capabilities_flag_on_loopback(self):
        self._enable()
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.get_json(),
            {"actions": True, "display": False, "displayIdleMinutes": 15},
        )

    def test_capabilities_flag_on_non_loopback(self):
        self._enable(loopback=False)
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "192.0.2.10"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.get_json(),
            {"actions": False, "display": False, "displayIdleMinutes": 15},
        )

    def test_capabilities_ipv6_loopback(self):
        self._enable()
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "::1"})
        self.assertEqual(
            resp.get_json(),
            {"actions": True, "display": False, "displayIdleMinutes": 15},
        )

    def test_disabled_post_is_403_and_runs_nothing(self):
        # Flag off: a loopback POST must not spawn anything.
        with mock.patch("app.subprocess.run") as run:
            resp = self._post_action("reboot", {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.get_json(), {"error": "system actions are disabled"})
            run.assert_not_called()

    def test_non_loopback_post_is_403(self):
        self._enable(loopback=False)
        with mock.patch("app.subprocess.run") as run:
            resp = self._post_action("reboot", {"REMOTE_ADDR": "192.0.2.10"})
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.get_json(), {"error": "system actions are disabled"})
            run.assert_not_called()

    def test_unknown_action_404(self):
        self._enable()
        for action in ("foo", "Poweroff", "reboot;ls"):
            resp = self._post_action(action, {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 404, action)

    def test_cross_origin_post_rejected(self):
        self._enable()
        resp = self.client.post(
            "/api/system/reboot",
            data="{}",
            content_type="application/json",
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
            headers={"Origin": "http://evil"},
        )
        self.assertEqual(resp.status_code, 403)
        self.assertIn("error", resp.get_json())

    def test_requires_json(self):
        self._enable()
        resp = self.client.post(
            "/api/system/reboot", data="{}", environ_base={"REMOTE_ADDR": "127.0.0.1"}
        )
        self.assertEqual(resp.status_code, 415)

    def test_rejects_unknown_body_fields(self):
        self._enable()
        resp = self.client.post(
            "/api/system/reboot",
            data=json.dumps({"force": True}),
            content_type="application/json",
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(resp.status_code, 400)

    def test_success_202_exact_argv_per_action(self):
        for action in self.ACTIONS:
            with self.subTest(action=action):
                self._enable()
                with mock.patch("app.subprocess.run") as run:
                    run.return_value = mock.Mock(returncode=0)
                    resp = self._post_action(action, {"REMOTE_ADDR": "127.0.0.1"})
                    self.assertEqual(resp.status_code, 202, action)
                    self.assertEqual(resp.get_json(), {"ok": True, "action": action})
                    self.assertEqual(run.call_count, 1)
                    args, kwargs = run.call_args
                    self.assertEqual(
                        args[0],
                        [
                            mock.ANY,  # absolute systemctl, resolved below
                            "start",
                            "--no-block",
                            f"bambuddy-kiosk-action@{action}.service",
                        ],
                    )
                    self.assertEqual(kwargs["timeout"], 10)
                    self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
                    self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
                    self.assertIs(kwargs["check"], False)

    def test_systemctl_path_absolute(self):
        self._enable()
        with mock.patch("app.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0)
            self._post_action("poweroff", {"REMOTE_ADDR": "127.0.0.1"})
            argv = run.call_args[0][0]
            self.assertTrue(os.path.isabs(argv[0]), argv[0])
            self.assertTrue(argv[0].endswith("systemctl"))

    def test_failure_502_fixed_message_no_output_leak(self):
        self._enable()
        with mock.patch("app.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=3, stdout="unit is masked\n", stderr="boom\n")
            resp = self._post_action("reboot", {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 502)
            body = resp.get_data(as_text=True)
            self.assertEqual(resp.get_json(), {"error": "system action failed"})
            self.assertNotIn("boom", body)
            self.assertNotIn("masked", body)

    def test_exception_502(self):
        self._enable()
        with mock.patch("app.subprocess.run", side_effect=OSError("no systemctl")):
            resp = self._post_action("reboot", {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 502)
            body = resp.get_data(as_text=True)
            self.assertEqual(resp.get_json(), {"error": "system action failed"})
            self.assertNotIn("no systemctl", body)

    def test_demo_mode_does_not_bypass_gating(self):
        self._make_demo()
        with mock.patch("app.subprocess.run") as run:
            resp = self._post_action("poweroff", {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 403)
            run.assert_not_called()
        self._enable()
        with mock.patch("app.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0)
            resp = self._post_action("poweroff", {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 202)
            run.assert_called_once()


# --------------------------------------------------------------------------- #
# Display power control                                                        #
# --------------------------------------------------------------------------- #


class DisplayControlTest(FacadeTestCase):
    def _enable_display(self, loopback=True):
        os.environ["KIOSK_DISPLAY_CONTROL"] = "1"
        return {"REMOTE_ADDR": "127.0.0.1" if loopback else "192.0.2.10"}

    def _post_display(self, state, environ=None):
        return self.client.post(
            f"/api/display/{state}",
            data="{}",
            content_type="application/json",
            environ_base=environ or {},
        )

    def test_capabilities_display_flag_off(self):
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIs(data["actions"], False)
        self.assertIs(data["display"], False)
        self.assertEqual(data["displayIdleMinutes"], 15)

    def test_capabilities_display_flag_on_loopback(self):
        self._enable_display()
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIs(data["display"], True)
        self.assertIs(data["actions"], False)
        self.assertEqual(data["displayIdleMinutes"], 15)

    def test_capabilities_display_flag_on_non_loopback(self):
        self._enable_display(loopback=False)
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "192.0.2.10"})
        self.assertEqual(resp.status_code, 200)
        self.assertIs(resp.get_json()["display"], False)

    def test_capabilities_display_ipv6_loopback(self):
        self._enable_display()
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "::1"})
        self.assertEqual(resp.status_code, 200)
        self.assertIs(resp.get_json()["display"], True)

    def test_idle_minutes_default(self):
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.get_json()["displayIdleMinutes"], 15)

    def test_idle_minutes_parsed(self):
        os.environ["KIOSK_DISPLAY_IDLE_MINUTES"] = "30"
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.get_json()["displayIdleMinutes"], 30)

    def test_idle_minutes_clamp_low(self):
        os.environ["KIOSK_DISPLAY_IDLE_MINUTES"] = "0"
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.get_json()["displayIdleMinutes"], 1)

    def test_idle_minutes_clamp_high(self):
        os.environ["KIOSK_DISPLAY_IDLE_MINUTES"] = "300"
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.get_json()["displayIdleMinutes"], 240)

    def test_idle_minutes_invalid_falls_back_to_default(self):
        os.environ["KIOSK_DISPLAY_IDLE_MINUTES"] = "abc"
        resp = self.client.get("/api/system", environ_base={"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.get_json()["displayIdleMinutes"], 15)

    def test_unknown_state_404(self):
        self._enable_display()
        for state in ("foo", "On", "display-on"):
            resp = self._post_display(state, {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 404, state)

    def test_disabled_post_is_403_and_runs_nothing(self):
        # Flag off: a loopback POST must not spawn anything.
        with mock.patch("app.subprocess.run") as run:
            resp = self._post_display("on", {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.get_json(), {"error": "display control is disabled"})
            run.assert_not_called()

    def test_non_loopback_post_is_403(self):
        self._enable_display(loopback=False)
        with mock.patch("app.subprocess.run") as run:
            resp = self._post_display("off", {"REMOTE_ADDR": "192.0.2.10"})
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.get_json(), {"error": "display control is disabled"})
            run.assert_not_called()

    def test_cross_origin_post_rejected(self):
        self._enable_display()
        with mock.patch("app.subprocess.run") as run:
            resp = self.client.post(
                "/api/display/on",
                data="{}",
                content_type="application/json",
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
                headers={"Origin": "http://evil"},
            )
            self.assertEqual(resp.status_code, 403)
            self.assertIn("error", resp.get_json())
            run.assert_not_called()

    def test_requires_json(self):
        self._enable_display()
        resp = self.client.post(
            "/api/display/on", data="{}", environ_base={"REMOTE_ADDR": "127.0.0.1"}
        )
        self.assertEqual(resp.status_code, 415)

    def test_rejects_unknown_body_fields(self):
        self._enable_display()
        resp = self.client.post(
            "/api/display/on",
            data=json.dumps({"force": True}),
            content_type="application/json",
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        self.assertEqual(resp.status_code, 400)

    def test_success_200_exact_argv_on(self):
        self._enable_display()
        with mock.patch("app.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0)
            resp = self._post_display("on", {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), {"ok": True, "display": "on"})
            self.assertEqual(run.call_count, 1)
            args, kwargs = run.call_args
            self.assertEqual(
                args[0],
                [mock.ANY, "start", "bambuddy-kiosk-action@display-on.service"],
            )
            self.assertEqual(kwargs["timeout"], 10)
            self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
            self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
            self.assertIs(kwargs["check"], False)

    def test_success_200_exact_argv_off_no_no_block(self):
        self._enable_display()
        with mock.patch("app.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0)
            resp = self._post_display("off", {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), {"ok": True, "display": "off"})
            self.assertEqual(run.call_count, 1)
            args, _ = run.call_args
            self.assertEqual(
                args[0],
                [mock.ANY, "start", "bambuddy-kiosk-action@display-off.service"],
            )
            self.assertNotIn("--no-block", args[0])

    def test_systemctl_path_absolute(self):
        self._enable_display()
        with mock.patch("app.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0)
            self._post_display("on", {"REMOTE_ADDR": "127.0.0.1"})
            argv = run.call_args[0][0]
            self.assertTrue(os.path.isabs(argv[0]), argv[0])
            self.assertTrue(argv[0].endswith("systemctl"))

    def test_failure_502_fixed_message_no_output_leak(self):
        self._enable_display()
        with mock.patch("app.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=3, stdout="unit is masked\n", stderr="boom\n")
            with self.assertLogs("bambuddy_kiosk", level="ERROR") as logs:
                resp = self._post_display("on", {"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 502)
        body = resp.get_data(as_text=True)
        self.assertEqual(resp.get_json(), {"error": "display control failed"})
        self.assertNotIn("boom", body)
        self.assertNotIn("masked", body)
        self.assertTrue(any("display control failure" in record for record in logs.output))

    def test_exception_502_no_output_leak(self):
        self._enable_display()
        with mock.patch("app.subprocess.run", side_effect=OSError("no systemctl")):
            with self.assertLogs("bambuddy_kiosk", level="ERROR") as logs:
                resp = self._post_display("on", {"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 502)
        body = resp.get_data(as_text=True)
        self.assertEqual(resp.get_json(), {"error": "display control failed"})
        self.assertNotIn("no systemctl", body)
        self.assertTrue(any("display control failure" in record for record in logs.output))

    def test_timeout_502(self):
        self._enable_display()
        with mock.patch("app.subprocess.run", side_effect=subprocess.TimeoutExpired("systemctl", 10)):
            with self.assertLogs("bambuddy_kiosk", level="ERROR") as logs:
                resp = self._post_display("on", {"REMOTE_ADDR": "127.0.0.1"})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.get_json(), {"error": "display control failed"})
        self.assertTrue(any("display control failure" in record for record in logs.output))

    def test_demo_mode_does_not_bypass_gating(self):
        self._make_demo()
        with mock.patch("app.subprocess.run") as run:
            resp = self._post_display("on", {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 403)
            run.assert_not_called()
        self._make_demo()
        self._enable_display()
        with mock.patch("app.subprocess.run") as run:
            run.return_value = mock.Mock(returncode=0)
            resp = self._post_display("on", {"REMOTE_ADDR": "127.0.0.1"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), {"ok": True, "display": "on"})
            run.assert_called_once()

    def test_display_requests_serialized_by_lock(self):
        self._enable_display()
        state = {"active": 0, "max_active": 0, "calls": 0}

        def fake_run(*args, **kwargs):
            state["calls"] += 1
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            time.sleep(0.05)
            state["active"] -= 1
            return mock.Mock(returncode=0)

        with mock.patch("app.subprocess.run", side_effect=fake_run):
            results = []

            def do_post():
                results.append(self._post_display("on", {"REMOTE_ADDR": "127.0.0.1"}))

            threads = [threading.Thread(target=do_post) for _ in range(3)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(state["calls"], 3)
        self.assertEqual(state["max_active"], 1)
        for resp in results:
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.get_json(), {"ok": True, "display": "on"})


if __name__ == "__main__":
    unittest.main()
