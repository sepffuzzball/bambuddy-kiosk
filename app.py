"""Kiosk HTTP facade for the Bambuddy `Live` backend.

The facade hosts the kiosk single-page app from ``web/`` and exposes a small
JSON API that the kiosk browser uses.  It deliberately does not know anything
about the internals of the upstream Bambuddy backend: the only coupling is the
``Live`` class exposed by a top-level ``bambuddy`` module (imported lazily) or,
when ``KIOSK_DEMO=1``, the in-process demo backend in ``demo.py``.

Security / robustness rules this module enforces:

* POST mutations only accept ``application/json`` bodies.
* Cross-origin browser mutations are rejected (CSRF guard).
* Upstream errors are never leaked to the client: responses are sanitised JSON
  ``{"error": ...}`` and never echo raw upstream text or credentials.
* The label agent is called with a strict timeout, without following redirects,
  and with credentials taken only from the environment.
* Scanned QR payloads are parsed locally (no URL fetch); setup / config QR codes
  and arbitrary URLs are rejected.  Scan requests are POSTed by the browser so
  a possibly-secret payload never lands in access logs, but GET stays supported.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import urlsplit

import requests
from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

app = Flask(__name__)

# Logger for the kiosk's own failure lines (label agent failures, in particular).
# The kiosk never logs the upstream token, request headers or environment values.
_LOGGER = logging.getLogger("bambuddy_kiosk")


# --------------------------------------------------------------------------- #
# Live backend management                                                     #
# --------------------------------------------------------------------------- #

_LIVE_INSTANCE = None


def _demo_enabled() -> bool:
    """Only the literal value ``1`` turns the demo backend on."""
    return os.environ.get("KIOSK_DEMO") == "1"


def _live_class():
    """Return the Live class to instantiate, importing lazily."""
    if _demo_enabled():
        import demo  # local, in-process demo backend
        return demo.Live
    import bambuddy  # upstream module; must be importable when demo is off
    return bambuddy.Live


def _get_live():
    """Return the process-wide singleton live backend instance."""
    global _LIVE_INSTANCE
    if _LIVE_INSTANCE is None:
        _LIVE_INSTANCE = _live_class()()
    return _LIVE_INSTANCE


def reset_live() -> None:
    """Drop the cached live instance (used by tests to swap backends)."""
    global _LIVE_INSTANCE
    _LIVE_INSTANCE = None


def _is_demo() -> bool:
    """True iff the active backend is the demo backend."""
    return type(_get_live()).__module__ == "demo"


# --------------------------------------------------------------------------- #
# Error helpers                                                               #
# --------------------------------------------------------------------------- #


def _err(message: str, status: int):
    return jsonify({"error": message}), status


# --------------------------------------------------------------------------- #
# Cross-origin / CSRF guard for mutations                                     #
# --------------------------------------------------------------------------- #


def _origin_parts(host: str):
    host_, port, ok, default = host.lower(), None, True, None
    if ":" in host_:
        candidate, p = host_.rsplit(":", 1)
        if p.isdigit():
            return candidate, int(p)
    return host_, None


def _same_origin() -> bool:
    """Whether the request's Origin header (if any) matches this host.

    A missing Origin (curl, same-origin GET, non-browser client) is allowed.
    """
    origin = request.headers.get("Origin")
    if not origin:
        return True
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    oh, op = _origin_parts(parts.netloc)
    rh, rp = _origin_parts(request.host)
    if oh != rh:
        return False
    default_port = 443 if parts.scheme == "https" else 80
    if op is None:
        op = default_port
    if rp is None:
        rp = default_port
    return op == rp


def _check_origin():
    """Reject cross-origin browser mutations with a 403."""
    if _same_origin():
        return None
    return _err("cross-origin request rejected", 403)


# --------------------------------------------------------------------------- #
# Validation helpers                                                          #
# --------------------------------------------------------------------------- #


def _require_json():
    if not request.is_json:
        return None, _err("expected application/json", 415)
    data = request.get_json(silent=True)
    if data is None or not isinstance(data, dict):
        return None, _err("invalid JSON body", 400)
    return data, None


def _reject_unknown(data, allowed):
    extra = set(data) - set(allowed)
    if extra:
        return _err("unknown field(s): " + ", ".join(sorted(extra)), 400)
    return None


def _v_text(value, name, maxlen):
    if not isinstance(value, str):
        return None, _err(f"{name} must be a string", 400)
    text = value.strip()
    if not text:
        return None, _err(f"{name} must not be empty", 400)
    if len(text) > maxlen:
        return None, _err(f"{name} is too long (max {maxlen})", 400)
    return text, None


def _v_int(value, name, min_val):
    if isinstance(value, bool) or not isinstance(value, int):
        return None, _err(f"{name} must be an integer", 400)
    if value < min_val:
        return None, _err(f"{name} must be >= {min_val}", 400)
    return value, None


def _v_weight(value):
    """Validate weight as a positive whole number of grams (1..100000).

    Rejects bools, strings, fractional values (e.g. ``500.5``), ``NaN``,
    infinities, values below 1 and above 100000.  Numbers that are numerically
    integral (e.g. ``500.0``) are accepted and returned as a plain integer.
    Finite-checking happens before any int cast so an infinity never overflows.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, _err("weight must be a whole number of grams", 400)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None, _err("weight must be a finite number", 400)
        if not value.is_integer():
            return None, _err("weight must be a whole number of grams", 400)
        try:
            weight = int(value)
        except (OverflowError, ValueError):
            return None, _err("weight must be a whole number of grams", 400)
    else:
        weight = value
    if weight < 1 or weight > 100000:
        return None, _err("weight must be between 1 and 100000 grams", 400)
    return weight, None


def _positive_id(value):
    """Normalise a recorded id that must be a positive whole number, or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 1:
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() and int(text) >= 1:
            return int(text)
    return None


# --------------------------------------------------------------------------- #
# Idempotency cache (POST /api/spools only)                                   #
# --------------------------------------------------------------------------- #

_IDEMPOTENCY_TTL = 60 * 60  # 1 hour
_IDEMPOTENCY_MAX = 1024
_IDEMPOTENCY_LOCK = threading.Lock()
_IDEMPOTENCY_CACHE = {}  # key -> {hash, status, result, created}


def _request_hash(payload) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _idem_evict(now: float) -> None:
    for key in list(_IDEMPOTENCY_CACHE):
        if now - _IDEMPOTENCY_CACHE[key]["created"] > _IDEMPOTENCY_TTL:
            del _IDEMPOTENCY_CACHE[key]
    while len(_IDEMPOTENCY_CACHE) > _IDEMPOTENCY_MAX:
        done = [k for k in _IDEMPOTENCY_CACHE if _IDEMPOTENCY_CACHE[k]["status"] == "done"]
        candidates = done or list(_IDEMPOTENCY_CACHE)
        oldest = min(candidates, key=lambda k: _IDEMPOTENCY_CACHE[k]["created"])
        del _IDEMPOTENCY_CACHE[oldest]


def _idem_begin(key: str, req_hash: str, now: float):
    """Reserve the key for an in-flight write; return an action + entry."""
    with _IDEMPOTENCY_LOCK:
        _idem_evict(now)
        entry = _IDEMPOTENCY_CACHE.get(key)
        if entry is None:
            _IDEMPOTENCY_CACHE[key] = {
                "hash": req_hash,
                "status": "pending",
                "result": None,
                "created": now,
            }
            if len(_IDEMPOTENCY_CACHE) > _IDEMPOTENCY_MAX:
                _idem_evict(now)
            return "reserved", None
        if entry["status"] == "pending":
            # an earlier attempt with this key is still in flight: outcome unknown
            return "ambiguous", entry
        if entry["hash"] == req_hash:
            return "replay", entry
        return "conflict", entry


def _idem_finish(key: str, result) -> None:
    with _IDEMPOTENCY_LOCK:
        entry = _IDEMPOTENCY_CACHE.get(key)
        if entry is not None:
            entry["status"] = "done"
            entry["result"] = result


def _idempotency_key() -> str | None:
    value = request.headers.get("Idempotency-Key")
    if not value:
        return None
    value = value.strip()
    return value or None


# --------------------------------------------------------------------------- #
# Scan code parsing (kiosk protocol + native Bambuddy payloads)                 #
# --------------------------------------------------------------------------- #

_KIOSK_RE = re.compile(r"^bambuddy-kiosk:(spool|printer|location):([0-9A-Za-z_-]+)$", re.I)
_AMS_KIOSK_RE = re.compile(r"^bambuddy-kiosk:ams:(\d+):(\d+)$", re.I)
_LOCATION_PATH_RE = re.compile(r"/inventory/locations/(\d+)/?$", re.I)
_LOCATION_SHORT_PATH_RE = re.compile(r"/locations/(\d+)/?$", re.I)
_AMS_PATH_RE = re.compile(r"/printers/(\d+)/ams/(\d+)/?$", re.I)
_SPOOL_PARAM_RE = re.compile(r"(?:[?&]|\b)spool=(\d+)", re.I)
_LOCATION_ID_PARAM_RE = re.compile(r"(?:[?&]|\b)location_id=(\d+)", re.I)


def _as_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
    return None


_AMS_KEYS_PRINTER = ("printer", "printerid", "pid")
_AMS_KEYS_AMS = ("ams", "amsid", "aid")


def _parse_ams_query(query: str):
    """Extract ``(printerId, amsId)`` from a query string, or None.

    Accepts ``printer`` / ``printerId`` / ``pid`` and ``ams`` / ``amsId`` /
    ``aid`` parameter names (case-insensitive), safely parsed from the raw
    query string without any URL fetching.
    """
    if not query:
        return None
    params = {}
    for pair in query.split("&"):
        if "=" in pair:
            key, value = pair.split("=", 1)
            params[key.lower()] = value
    pkey = next((k for k in _AMS_KEYS_PRINTER if k in params), None)
    akey = next((k for k in _AMS_KEYS_AMS if k in params), None)
    if not pkey or not akey:
        return None
    printer_id = _as_int(params[pkey])
    ams_id = _as_int(params[akey])
    if printer_id is None or ams_id is None:
        return None
    if printer_id < 1 or ams_id < 0:
        return None
    return printer_id, ams_id


def _parse_scan(text: str):
    """Parse a scanned payload into ``{kind, id, printerId?, amsId?}`` or None.

    Nothing is fetched: the code is interpreted locally.  Config / provisioning
    QR codes (``bambuddy://config``) are rejected before any other parsing, and
    unrecognised URLs return None so the caller can treat them as an unknown
    label.  Spoolman-only schemes/paths are deliberately not interpreted here:
    the native inventory ids they carry need not match the ids in this state.
    """
    text = (text or "").strip()
    if not text:
        return None

    # Exact config / provisioning key code: reject before any other parsing so a
    # ``bambuddy://config?url=..&key=..`` never masquerades as a target.
    if text.lower().startswith("bambuddy://config"):
        return None

    # Kiosk protocol: bambuddy-kiosk:<kind>:<id>  (ams uses printerId:amsId).
    m = _AMS_KIOSK_RE.match(text)
    if m:
        printer_id = int(m.group(1))
        ams_id = int(m.group(2))
        if printer_id < 1 or ams_id < 0:
            return None
        return {"kind": "ams", "id": ams_id, "printerId": printer_id, "amsId": ams_id}
    m = _KIOSK_RE.match(text)
    if m:
        kind = m.group(1).lower()
        ident = m.group(2)
        return {"kind": kind, "id": ident, "_raw": text}

    # Native Bambuddy destination paths (storage location / printer AMS unit).
    try:
        parts = urlsplit(text)
        path = parts.path
        query = parts.query
        scheme = parts.scheme
    except ValueError:
        path, query, scheme = text, "", ""

    m = _LOCATION_PATH_RE.search(path) or _LOCATION_SHORT_PATH_RE.search(path)
    if m:
        return {"kind": "location", "id": int(m.group(1)), "_raw": text}
    m = _AMS_PATH_RE.search(path)
    if m:
        printer_id = int(m.group(1))
        ams_id = int(m.group(2))
        if printer_id < 1 or ams_id < 0:
            return None
        return {"kind": "ams", "id": ams_id, "printerId": printer_id, "amsId": ams_id, "_raw": text}

    # Exact Bambuddy inventory deeplink for a location: /inventory?location_id=<id>.
    m = _LOCATION_ID_PARAM_RE.search(text)
    if m:
        return {"kind": "location", "id": int(m.group(1)), "_raw": text}

    # Native Bambuddy spool inventory: any payload carrying spool=<id>.
    m = _SPOOL_PARAM_RE.search(text)
    if m:
        return {"kind": "spool", "id": int(m.group(1)), "_raw": text}

    # Query-shaped AMS destination: printer=..&ams=.. (parsed manually).
    ams_target = _parse_ams_query(query)
    if ams_target is not None:
        printer_id, ams_id = ams_target
        return {"kind": "ams", "id": ams_id, "printerId": printer_id, "amsId": ams_id, "_raw": text}

    # A bare numeric string (any length, including a single digit) is a native
    # Bambuddy spool id.
    if scheme == "" and path.isdigit():
        return {"kind": "spool", "id": int(path), "_raw": text}

    return None


def _resolve_id(items, ident, min_val):
    """Resolve an identifier to a known positive whole id, or None.

    A numeric identifier must correspond to an item actually present in the
    state, so a scan of a spool/printer/location that no longer exists (or was
    typed with an arbitrary number) is not trusted.  A non-numeric identifier is
    looked up against each item's ``name``/``code``/``id`` via plain dict
    comparison only (no eval, never mis-parsed input) and, if matched, is
    resolved to that item's own id.
    """
    n = _as_int(ident)
    if n is not None:
        if n < min_val:
            return None
        for item in items:
            if isinstance(item, dict):
                try:
                    if int(item.get("id")) == n:
                        return n
                except (TypeError, ValueError):
                    continue
        return None
    needle = str(ident).strip()
    if not needle:
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        for field in ("name", "code", "id"):
            value = item.get(field)
            if value is not None and str(value) == needle:
                item_id = _as_int(item.get("id"))
                if item_id is not None and item_id >= min_val:
                    return item_id
    return None


def _ams_known(printers, printer_id, ams_id):
    """Whether ``ams_id`` is an AMS unit known to exist on ``printer_id``."""
    for item in printers:
        if not isinstance(item, dict):
            continue
        try:
            if int(item.get("id")) != printer_id:
                continue
        except (TypeError, ValueError):
            continue
        for ams in item.get("ams", []):
            if not isinstance(ams, dict):
                continue
            try:
                if int(ams.get("id")) == ams_id:
                    return True
            except (TypeError, ValueError):
                continue
        return False
    return False


def _resolve_scan(parsed):
    """Resolve custom identifiers and confirm ids exist in state, or None.

    Every id reported by a successful scan must already be known in the current
    state.  A scan of a spool/printer/location that no longer exists, or an AMS
    unit that is not on the known printer, returns None so the caller reports an
    unknown label rather than trusting an id that is not present.
    """
    state = _get_live().state()
    kind = parsed["kind"]
    try:
        if kind in ("spool", "printer", "location"):
            items = state.get(kind + "s", [])
            resolved = _resolve_id(items, parsed.get("id"), 1)
            if resolved is None:
                return None
            parsed["id"] = resolved
            return parsed
        if kind == "ams":
            printer_id = parsed.get("printerId")
            resolved_pid = _resolve_id(state.get("printers", []), printer_id, 1)
            if resolved_pid is None:
                return None
            ams_id = _as_int(parsed.get("amsId"))
            if ams_id is None or ams_id < 0:
                return None
            if not _ams_known(state.get("printers", []), resolved_pid, ams_id):
                return None
            parsed["printerId"] = resolved_pid
            parsed["id"] = ams_id
            parsed["amsId"] = ams_id
            return parsed
    except Exception:
        return None
    return None


# --------------------------------------------------------------------------- #
# Label agent                                                                 #
# --------------------------------------------------------------------------- #


def _label_url() -> str | None:
    base = os.environ.get("LABEL_AGENT_URL")
    if not base:
        return None
    return base.rstrip("/") + "/print"


def _label_timeout() -> float:
    """The label HTTP timeout, always strictly above the agent print limit.

    The label agent serialises prints and enforces its own ``LABEL_AGENT_PRINT_
    TIMEOUT`` (bounded at 60s).  Our HTTP timeout must be strictly longer than
    that so an in-progress print is never cut off by us.  ``LABEL_AGENT_PRINT_
    LIMIT`` may override the assumed limit; the agent's own ``LABEL_AGENT_PRINT_
    TIMEOUT`` is used as a fallback since it is the real upper bound on print
    time (the default of 60s is the agent's hard cap).
    """
    try:
        timeout = float(os.environ.get("LABEL_AGENT_TIMEOUT", "75"))
    except ValueError:
        timeout = 75.0
    print_limit_raw = os.environ.get("LABEL_AGENT_PRINT_LIMIT") or os.environ.get("LABEL_AGENT_PRINT_TIMEOUT") or "60"
    try:
        print_limit = float(print_limit_raw)
    except ValueError:
        print_limit = 60.0
    if timeout < 0:
        timeout = 0.0
    if print_limit < 0:
        print_limit = 0.0
    return max(timeout, print_limit + 1.0)


# --------------------------------------------------------------------------- #
# Static / app                                                                #
# --------------------------------------------------------------------------- #


@app.route("/")
def index():
    return send_from_directory(WEB_DIR, "index.html")


@app.route("/app.js")
def app_js():
    return send_from_directory(WEB_DIR, "app.js")


@app.route("/scan.js")
def scan_js():
    return send_from_directory(WEB_DIR, "scan.js")


@app.route("/style.css")
def style_css():
    return send_from_directory(WEB_DIR, "style.css")


@app.route("/<path:filename>")
def asset(filename):
    return send_from_directory(WEB_DIR, filename)


@app.route("/health", methods=["GET"])
def api_health():
    # Liveness probe: no URLs, no credentials - never leaks configuration.
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
# API: state                                                                  #
# --------------------------------------------------------------------------- #


@app.route("/api/state", methods=["GET"])
def api_state():
    try:
        data = _get_live().state()
    except Exception:
        return _err("backend error", 500)
    if not isinstance(data, dict):
        return _err("backend error", 500)
    payload = dict(data)
    payload["demo"] = _is_demo()
    return jsonify(payload)


# --------------------------------------------------------------------------- #
# API: create spool (with optional idempotency)                               #
# --------------------------------------------------------------------------- #


@app.route("/api/spools", methods=["POST"])
def api_create_spool():
    origin_err = _check_origin()
    if origin_err:
        return origin_err
    data, err = _require_json()
    if err:
        return err
    err = _reject_unknown(data, {"name", "material", "color", "weight", "brand", "colorName"})
    if err:
        return err

    name, err = _v_text(data.get("name"), "name", 200)
    if err:
        return err
    material, err = _v_text(data.get("material"), "material", 100)
    if err:
        return err
    color, err = _v_text(data.get("color"), "color", 60)
    if err:
        return err
    weight, err = _v_weight(data.get("weight"))
    if err:
        return err

    payload = {"name": name, "material": material, "color": color, "weight": weight}

    # Optional brand / colorName (trimmed, 1..64 chars). Both are included in the
    # idempotency hash so a retry with different values is not treated as a replay.
    if "brand" in data:
        brand, err = _v_text(data["brand"], "brand", 64)
        if err:
            return err
        payload["brand"] = brand
    if "colorName" in data:
        color_name, err = _v_text(data["colorName"], "colorName", 64)
        if err:
            return err
        payload["colorName"] = color_name

    key = _idempotency_key()
    if key:
        req_hash = _request_hash(payload)
        now = time.time()
        action, entry = _idem_begin(key, req_hash, now)
        if action == "ambiguous":
            return _err("request in progress", 409)
        if action == "conflict":
            return _err("idempotency key reused with a different request", 409)
        if action == "replay":
            status, body = entry["result"]
            return jsonify(body), status
        # action == "reserved": forward below

    try:
        sid = _get_live().create_spool(payload)
    except Exception:
        result = (500, {"error": "failed to create spool"})
        if key:
            _idem_finish(key, result)
        return jsonify(result[1]), result[0]

    normalized = _positive_id(sid)
    if normalized is None:
        result = (500, {"error": "backend returned invalid id"})
        if key:
            _idem_finish(key, result)
        return jsonify(result[1]), result[0]

    result = (201, {"id": normalized})
    if key:
        _idem_finish(key, result)
    return jsonify(result[1]), result[0]


# --------------------------------------------------------------------------- #
# API: assign                                                                 #
# --------------------------------------------------------------------------- #


def _find_item(state, key, ident):
    for item in state.get(key, []):
        try:
            if int(item.get("id")) == int(ident):
                return item
        except (TypeError, ValueError):
            continue
    return None


def _printer_has_ams_slot(printer, ams_id, slot):
    """Check that a printer declares AMS unit ``ams_id`` and slot ``slot``.

    Returns ``"ok"`` when both exist, ``"ams"`` when the AMS unit is absent,
    ``"slot"`` when the AMS exists but the slot does not, or ``"printer"`` when
    ``printer`` is not a usable dict.  ``ams_id``/``slot`` of ``0`` are valid.
    """
    if not isinstance(printer, dict):
        return "printer"
    for ams in printer.get("ams", []):
        if not isinstance(ams, dict):
            continue
        try:
            if int(ams.get("id")) != ams_id:
                continue
        except (TypeError, ValueError):
            continue
        for slot_entry in ams.get("slots", []):
            if not isinstance(slot_entry, dict):
                continue
            try:
                if int(slot_entry.get("slot")) == slot:
                    return "ok"
            except (TypeError, ValueError):
                continue
        return "slot"
    return "ams"


def _placement_cleanup_error():
    """Return the upstream ``PlacementCleanupError`` class, or None.

    The ``bambuddy`` module is imported lazily and may not be available (e.g. in
    a demo or test context), so this always returns a class reference or None
    rather than raising.
    """
    try:
        import bambuddy
    except Exception:
        return None
    return getattr(bambuddy, "PlacementCleanupError", None)


@app.route("/api/assign", methods=["POST"])
def api_assign():
    origin_err = _check_origin()
    if origin_err:
        return origin_err
    data, err = _require_json()
    if err:
        return err
    err = _reject_unknown(data, {"spoolId", "locationId", "printerId", "amsId", "slot"})
    if err:
        return err

    if "spoolId" not in data:
        return _err("spoolId is required", 400)
    spool_id, err = _v_int(data["spoolId"], "spoolId", 1)
    if err:
        return err

    has_location = "locationId" in data
    has_printer = any(k in data for k in ("printerId", "amsId", "slot"))
    if has_location and has_printer:
        return _err("provide either locationId or printerId/amsId/slot", 400)
    if not has_location and not has_printer:
        return _err("provide either locationId or printerId/amsId/slot", 400)

    state = _get_live().state()
    if not _find_item(state, "spools", spool_id):
        return _err("spool not found", 404)

    if has_location:
        if any(k in data for k in ("printerId", "amsId", "slot")):
            return _err("cannot mix locationId with a printer assignment", 400)
        location_id, err = _v_int(data["locationId"], "locationId", 1)
        if err:
            return err
        if not _find_item(state, "locations", location_id):
            return _err("location not found", 404)
        payload = {"spoolId": spool_id, "locationId": location_id}
    else:
        for field in ("printerId", "amsId", "slot"):
            if field not in data:
                return _err(f"{field} is required", 400)
        printer_id, err = _v_int(data["printerId"], "printerId", 1)
        if err:
            return err
        ams_id, err = _v_int(data["amsId"], "amsId", 0)
        if err:
            return err
        slot, err = _v_int(data["slot"], "slot", 0)
        if err:
            return err
        printer = _find_item(state, "printers", printer_id)
        if printer is None:
            return _err("printer not found", 404)
        check = _printer_has_ams_slot(printer, ams_id, slot)
        if check == "ams":
            return _err("AMS not found on printer", 404)
        if check == "slot":
            return _err("slot not found on printer", 404)
        payload = {"spoolId": spool_id, "printerId": printer_id, "amsId": ams_id, "slot": slot}

    try:
        _get_live().assign(payload)
    except Exception as exc:
        cleanup = _placement_cleanup_error()
        if cleanup is not None and isinstance(exc, cleanup):
            return _err("Placement partially applied. Check the spool in Bambuddy before retrying.", 409)
        return _err("assign failed", 500)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
# API: thumbnail                                                              #
# --------------------------------------------------------------------------- #


@app.route("/api/printers/<int:printer_id>/thumbnail", methods=["GET"])
def api_thumbnail(printer_id):
    try:
        state = _get_live().state()
    except Exception:
        return _err("backend error", 500)
    if not _find_item(state, "printers", printer_id):
        return _err("printer not found", 404)
    try:
        blob, mime = _get_live().thumbnail(printer_id)
    except Exception:
        return _err("printer not found", 404)
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return _err("bad thumbnail", 502)
    return Response(blob, mimetype=(mime or "application/octet-stream"))


# --------------------------------------------------------------------------- #
# API: labels                                                                 #
# --------------------------------------------------------------------------- #


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _is_hex_color(value: str) -> bool:
    """Whether ``value`` is a ``#RRGGBB``/``#RRGGBBAA`` hex colour string."""
    s = value.strip()
    if s.startswith("#"):
        s = s[1:]
    return len(s) in (6, 8) and all(c in _HEX_DIGITS for c in s)


def _label_agent_payload(kind: str, ident: int, name: str, item: dict) -> dict:
    """Build the JSON body sent to the label agent.

    Location requests carry only ``{kind, id, name}``. Spool requests also
    forward ``brand``, ``material`` and ``color`` when the spool has them; the
    ``color`` value is the spool's ``colorName``, falling back to the
    spool's ``color`` only when that is a non-hex word. Missing optional fields
    are simply omitted.
    """
    payload = {"kind": kind, "id": ident, "name": name}
    if kind != "spool":
        return payload

    brand = item.get("brand")
    if isinstance(brand, str) and brand.strip():
        payload["brand"] = brand.strip()

    material = item.get("material")
    if isinstance(material, str) and material.strip():
        payload["material"] = material.strip()

    color = item.get("colorName")
    if not (isinstance(color, str) and color.strip()):
        color = item.get("color")
        if not (isinstance(color, str) and color.strip() and not _is_hex_color(color)):
            color = None
    if isinstance(color, str) and color.strip():
        payload["color"] = color.strip()

    return payload


# Fixed, sanitised responses for label-agent failures. The agent's raw body is
# never passed through; every non-2xx status is mapped to a fixed message, and
# each category is only ever logged (never a secret) on the kiosk side.
# Keys are the agent's HTTP status; the value is (kiosk status, message, category).
_LABEL_ERROR_MAP = {
    400: (502, "Label service rejected the request.", "bad_request"),
    401: (502, "Label service rejected the kiosk's token. Check LABEL_AGENT_TOKEN.", "token_rejected"),
    409: (409, "Printer is busy with another label. Try again in a moment.", "busy"),
    413: (502, "Label service rejected the request.", "bad_request"),
    502: (502, "Printer did not respond. Check that it is on and has labels loaded.", "printer_unresponsive"),
    504: (504, "Printer timed out. Check whether a label came out before retrying.", "printer_timeout"),
}
_LABEL_UNREACHABLE = (502, "Label service is not running.", "unreachable")
_LABEL_TIMEOUT = (504, "Printer timed out. Check whether a label came out before retrying.", "printer_timeout")
_LABEL_OTHER = (502, "Label service error.", "label_error")


@app.route("/api/labels", methods=["POST"])
def api_label():
    origin_err = _check_origin()
    if origin_err:
        return origin_err
    data, err = _require_json()
    if err:
        return err
    err = _reject_unknown(data, {"kind", "id"})
    if err:
        return err

    kind = data.get("kind")
    if kind not in ("spool", "location"):
        return _err("kind must be 'spool' or 'location'", 400)
    ident, err = _v_int(data.get("id"), "id", 1)
    if err:
        return err

    try:
        state = _get_live().state()
    except Exception:
        return _err("backend error", 500)

    key_name = "spools" if kind == "spool" else "locations"
    item = _find_item(state, key_name, ident)
    if item is None:
        return _err(f"{kind} not found", 404)
    name = item.get("name") or item.get("material") or f"{kind} {ident}"

    if _is_demo():
        # Demo backend simulates the label print: no physical printer.
        return jsonify({"ok": True, "demo": True})

    url = _label_url()
    token = os.environ.get("LABEL_AGENT_TOKEN")
    if not url or not token:
        return _err("label agent not configured", 500)

    try:
        response = requests.post(
            url,
            headers={"Authorization": "Bearer " + token},
            json=_label_agent_payload(kind, ident, name, item),
            timeout=_label_timeout(),
            allow_redirects=False,
        )
    except requests.exceptions.Timeout:
        status, message, category = _LABEL_TIMEOUT
        _LOGGER.error("label agent failure: %s %s", status, category)
        return _err(message, status)
    except requests.RequestException:
        status, message, category = _LABEL_UNREACHABLE
        _LOGGER.error("label agent failure: %s %s", status, category)
        return _err(message, status)

    if response.status_code < 200 or response.status_code >= 300:
        status, message, category = _LABEL_ERROR_MAP.get(
            response.status_code, _LABEL_OTHER
        )
        _LOGGER.error("label agent failure: %s %s", status, category)
        return _err(message, status)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
# API: scan (POST preferred, GET retained)                                    #
# --------------------------------------------------------------------------- #


@app.route("/api/scan", methods=["GET", "POST"])
def api_scan():
    if request.method == "POST":
        data, err = _require_json()
        if err:
            return err
        err = _reject_unknown(data, {"code"})
        if err:
            return err
        code = data.get("code")
        if not isinstance(code, str) or not code.strip():
            return _err("missing code", 400)
    else:
        code = request.args.get("code", "")
        if not isinstance(code, str) or not code.strip():
            return _err("missing code", 400)

    parsed = _parse_scan(code)
    if parsed is None:
        # generic message: never echo the scanned payload (may hold a secret)
        return _err("unknown label", 404)

    resolved = _resolve_scan(parsed)
    if resolved is None:
        return _err("unknown label", 404)

    # The frontend expects only kind/id/(printerId/amsId); drop internal keys.
    result = {"kind": resolved["kind"], "id": resolved["id"]}
    if resolved["kind"] == "ams":
        result["printerId"] = resolved["printerId"]
        result["amsId"] = resolved["amsId"]
    return jsonify(result)


# --------------------------------------------------------------------------- #
# API: system actions (poweroff / reboot / app-stop / app-restart)             #
# --------------------------------------------------------------------------- #

_SYSTEM_ACTIONS = ("poweroff", "reboot", "app-stop", "app-restart")
_SYSTEM_ACTION_RE = re.compile(r"^[a-z][a-z0-9-]*$")

# Display power control (DPMS off/on via the root action unit). Shared lock so
# concurrent display requests are applied one at a time, keeping off/on ordered.
_DISPLAY_STATES = ("on", "off")
_DISPLAY_LOCK = threading.Lock()


def _system_actions_enabled() -> bool:
    """System actions require the explicit env opt-in."""
    return os.environ.get("KIOSK_SYSTEM_ACTIONS") == "1"


def _request_loopback() -> bool:
    """True only for clients whose source address is this host."""
    addr = request.remote_addr
    return addr in ("127.0.0.1", "::1")


def _system_actions_available() -> bool:
    return _system_actions_enabled() and _request_loopback()


def _systemctl():
    """Absolute systemctl path resolved at call time, with a static fallback."""
    return shutil.which("systemctl") or "/usr/bin/systemctl"


def _display_control_enabled() -> bool:
    """Display power control requires the explicit env opt-in."""
    return os.environ.get("KIOSK_DISPLAY_CONTROL") == "1"


def _display_control_available() -> bool:
    return _display_control_enabled() and _request_loopback()


def _display_idle_minutes() -> int:
    """The display sleep threshold in minutes, clamped to 1..240.

    A non-integer or unset value falls back to 15 (the default); out-of-range
    values are clamped rather than rejected so a bad env var never disables the
    screen saver silently in a dangerous way.
    """
    try:
        value = int(os.environ.get("KIOSK_DISPLAY_IDLE_MINUTES", "15"))
    except (TypeError, ValueError):
        return 15
    return min(max(value, 1), 240)


def _run_display_action(state: str) -> bool:
    """Start the display action unit via systemctl; True on a clean spawn.

    Runs blocking (no ``--no-block``) so an on/off sequence applies strictly in
    request order - the shared ``_DISPLAY_LOCK`` ensures only one runs at a
    time. Never raises, never leaks the underlying output: the caller maps any
    failure to a single fixed error string.
    """
    argv = ["systemctl", "start", f"bambuddy-kiosk-action@display-{state}.service"]
    try:
        completed = subprocess.run(
            [_systemctl()] + argv[1:],
            timeout=10,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except Exception:
        return False
    return completed.returncode == 0


def _system_action_unit(action: str) -> str:
    return f"bambuddy-kiosk-action@{action}.service"


def _run_system_action(action: str) -> bool:
    """Start the root action unit via systemctl; True on a clean spawn.

    Never raises, never leaks the underlying output: the caller maps any
    failure to a single fixed error string.
    """
    argv = ["systemctl", "start", "--no-block", _system_action_unit(action)]
    try:
        completed = subprocess.run(
            [_systemctl()] + argv[1:],
            timeout=10,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except Exception:
        return False
    return completed.returncode == 0


@app.route("/api/system", methods=["GET"])
def api_system():
    return jsonify({
        "actions": _system_actions_available(),
        "display": _display_control_available(),
        "displayIdleMinutes": _display_idle_minutes(),
    })


@app.route("/api/display/<state>", methods=["POST"])
def api_display(state):
    if state not in _DISPLAY_STATES:
        return _err("not found", 404)
    origin_err = _check_origin()
    if origin_err:
        return origin_err
    if not _display_control_available():
        return _err("display control is disabled", 403)
    data, err = _require_json()
    if err:
        return err
    err = _reject_unknown(data, ())
    if err:
        return err
    with _DISPLAY_LOCK:
        ok = _run_display_action(state)
    if not ok:
        _LOGGER.error("display control failure: %s", state)
        return _err("display control failed", 502)
    return jsonify({"ok": True, "display": state})


@app.route("/api/system/<action>", methods=["POST"])
def api_system_action(action):
    if not _SYSTEM_ACTION_RE.match(action) or action not in _SYSTEM_ACTIONS:
        return _err("not found", 404)
    origin_err = _check_origin()
    if origin_err:
        return origin_err
    if not _system_actions_available():
        return _err("system actions are disabled", 403)
    data, err = _require_json()
    if err:
        return err
    err = _reject_unknown(data, ())
    if err:
        return err
    if not _run_system_action(action):
        return _err("system action failed", 502)
    return jsonify({"ok": True, "action": action}), 202


# --------------------------------------------------------------------------- #
# Error handling (sanitised JSON, no raw upstream output)                      #
# --------------------------------------------------------------------------- #


@app.errorhandler(Exception)
def _handle_exception(error):
    if isinstance(error, HTTPException):
        message = {
            404: "not found",
            405: "method not allowed",
            415: "expected application/json",
        }.get(error.code, error.name.lower())
        return jsonify({"error": message}), error.code
    return jsonify({"error": "internal server error"}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
