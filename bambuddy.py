"""Server-side adapter over the BAMBUddy REST API (upstream v1.3.2 contracts).

This module replaces a hardcoded or proxied inventory with a thin, read-mostly
client that talks directly to a running BAMBUddy backend over HTTPS. The
upstream is authoritative: the kiosk keeps no local inventory and always
re-reads the current state from the server.

Only the routes defined by the upstream ``inventory`` and ``printers`` routers
are used, always under the configured API prefix (default ``/api/v1``), and only
the built-in inventory (``/inventory``) rather than the Spoolman proxy
(``/spoolman/inventory``). Requests are authenticated with the ``X-API-Key``
header, never follow redirects, use finite timeouts, and never splice caller
supplied URLs into requests.

Environment
-----------
``BAMBUDDY_URL``
    Origin (``https://host``) or a full base including the API prefix
    (``https://host/api/v1``). If the prefix is absent it is appended.
``BAMBUDDY_API_KEY``
    The API key sent as the ``X-API-Key`` header.
``PRINTER_IDS``
    Optional comma-separated list of printer ids. When set, ``state()``,
    ``assign()`` and ``thumbnail()`` are restricted to those printers.

The constructor accepts explicit values for all three so callers (and tests)
need not set environment variables.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_API_PREFIX = "/api/v1"
DEFAULT_TIMEOUT = 10.0

# The H3C's rack AMS 3H is reported as unit 32 with nine physical slots (0-8).
RACK_AMS_ID = 32
RACK_LAYOUT = "rack-3h"

# The external (bypass) inputs are synthesised as one unit, id 255. Bambu Studio
# global tray ids: 254/255 are the generic external inputs, 247-253 are the rack
# printer's per-hotend external ports (physical position = 256 - id). Positions
# 2 and 4 have no external bypass path and are AMS-only. The id 254/255 pair are
# the only external inputs on a non-rack printer and carry no rack position.
EXTERNAL_AMS_ID = 255
EXTERNAL_LAYOUT = "external"
EXTERNAL_DEPUTY_ID = 254
EXTERNAL_MAIN_ID = 255
RACK_EXTERNAL_MIN = 247
RACK_EXTERNAL_MAX = 253
NO_BYPASS_POSITIONS = (2, 4)

# Serialises all kiosk placements in this process. Slot assignment and storage
# PATCH are independent upstream, so two concurrent requests could otherwise
# interleave and leave a spool in two places (or clear a slot the other one just
# assigned). Holding a process-wide lock makes placement exclusive.
_PLACEMENT_LOCK = threading.Lock()

# Bounded media download. The upstream cover endpoint serves a PNG pulled from
# a 3MF; we refuse to buffer more than this and refuse to accept a claimed
# Content-Length that would exceed it.
MAX_MEDIA_BYTES = 5 * 1024 * 1024
_MEDIA_CHUNK_BYTES = 64 * 1024

# Mime types we accept for printer media. The cover endpoint always returns
# image/png, but we allow the common still-image types so a future camera
# snapshot does not need a contract change.
ALLOWED_IMAGE_MIMES = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/gif"}
)

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


class BambuddyError(Exception):
    """Base error for the adapter."""


class ConfigError(BambuddyError):
    """Raised when required configuration is missing or malformed."""


class AuthError(BambuddyError):
    """Raised for 401/403 responses from the upstream."""


class NotFoundError(BambuddyError):
    """Raised for 404 responses from the upstream."""


class UnavailableError(BambuddyError):
    """Raised for transport failures, 5xx and (unfollowed) redirects."""


class MediaError(BambuddyError):
    """Raised when a media response is not a supported image or is too large."""


class UnknownDestinationError(BambuddyError):
    """Raised when a placement targets a printer outside PRINTER_IDS."""


class PlacementError(BambuddyError):
    """Base error for placement operations."""


class PlacementCleanupError(PlacementError):
    """The primary placement applied but slot/bin cleanup failed (partial).

    Raised only after the carrying write (a bin PATCH or a slot assignment) has
    succeeded, so a caller sees this as a partial outcome, not a clean success.
    """


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Record that redirects must not be followed.

    Returning ``None`` from ``redirect_request`` makes urllib raise an
    ``HTTPError`` for the 3xx instead of silently following it, so a redirect is
    surfaced as ``UnavailableError`` rather than double-fetching.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _coerce_int(value: Any, field: str) -> int | None:
    """Best-effort integer coercion returning None for unparseable values."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _normalize_hex_color(value: Any) -> str | None:
    """Return a ``#RRGGBB`` / ``#RRGGBBAA`` hex string, or None if not hex.

    The upstream stores opaque RGBA values without a leading ``#`` (e.g.
    ``FFFFFFFF``). The kiosk swatch renderer only understands hex, so we
    normalise the value to a hex string. Non-hex values (a human readable
    colour name) are passed through unchanged, which keeps them usable as a
    CSS colour while never fabricating a hex value.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    s = value.strip()
    if not s:
        return None
    if s.startswith("#"):
        s = s[1:]
    if len(s) in (6, 8) and all(c in _HEX_DIGITS for c in s):
        return "#" + s
    return value


def _color_to_rgba(value: Any) -> str | None:
    """Convert a hex colour to the upstream 8-char RGBA form (no ``#``)."""
    if not isinstance(value, str):
        return None
    s = value.strip().lstrip("#")
    if len(s) == 3 and all(c in _HEX_DIGITS for c in s):
        s = "".join(c * 2 for c in s)
    if len(s) == 6 and all(c in _HEX_DIGITS for c in s):
        return (s + "FF").upper()
    if len(s) == 8 and all(c in _HEX_DIGITS for c in s):
        return s.upper()
    return None


def _spool_title(row: dict) -> str:
    """Human label for a spool for the kiosk (brand + material + colour)."""
    parts = [str(row.get(k) or "").strip() for k in ("brand", "material", "color_name")]
    joined = " ".join(p for p in parts if p)
    return joined or "Unknown spool"


class Live:
    """Adapter over the BAMBUddy REST API.

    Instantiate with ``Live()`` to read configuration from the environment, or
    pass ``base_url``/``api_key``/``printer_ids`` explicitly. ``urlopen`` may be
    supplied to inject a transport (used by tests); it must accept a
    ``urllib.request.Request`` and a ``timeout`` keyword.
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        printer_ids: str | list[int] | set[int] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        urlopen=None,
    ):
        base_url = base_url or os.environ.get("BAMBUDDY_URL")
        api_key = api_key if api_key is not None else os.environ.get("BAMBUDDY_API_KEY")
        if printer_ids is None:
            printer_ids = os.environ.get("PRINTER_IDS")

        if not base_url:
            raise ConfigError("BAMBUDDY_URL is required")
        if not api_key:
            raise ConfigError("BAMBUDDY_API_KEY is required")

        base_url = base_url.strip().rstrip("/")
        if not base_url.startswith(("http://", "https://")):
            raise ConfigError(f"BAMBUDDY_URL must be an HTTP(S) origin, got {base_url!r}")
        if not base_url.endswith(DEFAULT_API_PREFIX):
            base_url += DEFAULT_API_PREFIX

        self.base_url = base_url
        self.api_key = api_key
        self.timeout = timeout
        self.printer_ids = self._parse_printer_ids(printer_ids)
        self._urlopen = urlopen if urlopen is not None else self._default_urlopen
        self._opener = None

    # -- configuration -----------------------------------------------------

    @staticmethod
    def _parse_printer_ids(value) -> set[int] | None:
        """Parse PRINTER_IDS into a set of ints, or None when unset/empty.

        An empty result is treated as "all printers" so a blank variable does
        not accidentally zero out the machine list.
        """
        if value is None:
            return None
        if isinstance(value, (set, frozenset)):
            ids = {int(v) for v in value if _coerce_int(v, "PRINTER_IDS") is not None}
            return ids or None
        if isinstance(value, (list, tuple)):
            raw = value
        else:
            raw = str(value).split(",")
        ids: set[int] = set()
        for token in raw:
            parsed = _coerce_int(str(token).strip(), "PRINTER_IDS")
            if parsed is not None:
                ids.add(parsed)
        return ids or None

    def _ensure_printer_allowed(self, printer_id: int) -> None:
        if self.printer_ids is not None and printer_id not in self.printer_ids:
            raise UnknownDestinationError(f"Printer {printer_id} is not in PRINTER_IDS")

    def _allowed_printer_id(self, row: dict) -> int | None:
        printer_id = _coerce_int(row.get("id"), "printer.id")
        if printer_id is None:
            return None
        if self.printer_ids is not None and printer_id not in self.printer_ids:
            return None
        return printer_id

    # -- transport ---------------------------------------------------------

    def _make_opener(self):
        return urllib.request.build_opener(_NoRedirectHandler())

    def _default_urlopen(self, req, timeout=None):
        if self._opener is None:
            self._opener = self._make_opener()
        return self._opener.open(req, timeout=timeout if timeout is not None else self.timeout)

    def _url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return self.base_url + (path if path.startswith("/") else "/" + path)

    def _headers(self) -> dict[str, str]:
        return {
            "X-API-Key": self.api_key,
            "Accept": "application/json",
        }

    def _open(self, req):
        """Perform one request, converting upstream failures to exceptions."""
        try:
            return self._urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            code = exc.code
            if code in (401, 403):
                raise AuthError(f"Upstream rejected the API key (HTTP {code})") from exc
            if code == 404:
                raise NotFoundError(str(exc)) from exc
            if 300 <= code < 400:
                raise UnavailableError(f"Upstream redirected (HTTP {code})") from exc
            raise UnavailableError(f"Upstream error (HTTP {code}): {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise UnavailableError(f"Upstream unreachable: {exc.reason}") from exc
        except (TimeoutError, ConnectionError, OSError) as exc:
            raise UnavailableError(f"Upstream transport error: {exc}") from exc

    def _json(self, method: str, path: str, body: dict | None = None):
        """Perform a JSON request/response round trip."""
        url = self._url(path)
        data = None
        headers = self._headers()
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        resp = self._open(req)
        raw = resp.read()
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise UnavailableError("Upstream returned malformed JSON") from exc

    def _get_all(self, method: str, path: str, page_param: str = "page") -> list:
        """Fetch a full list, following pagination when the response is paged.

        The upstream inventory locations/spools routes return plain JSON arrays.
        If a proxy or future version returns a paged envelope (``results`` /
        ``items`` / ``data`` plus ``next``) we follow it rather than truncating.
        """
        collected: list = []
        cursor_path = path
        guard = 0

        while True:
            guard += 1
            if guard > 1000:
                break
            data = self._json(method, cursor_path)
            if isinstance(data, list):
                collected.extend(data)
                break
            if not isinstance(data, dict):
                break

            items = None
            for key in ("results", "items", "data"):
                candidate = data.get(key)
                if isinstance(candidate, list):
                    items = candidate
                    break
            if items is None:
                break
            collected.extend(items)

            nxt = data.get("next")
            if not nxt:
                break
            if isinstance(nxt, int):
                cursor_path = f"{path}?{page_param}={nxt}"
            elif isinstance(nxt, str) and nxt.strip():
                nxt = nxt.strip()
                if nxt.startswith("http://") or nxt.startswith("https://"):
                    # Follow a same-origin absolute URL. If the upstream points
                    # at an external host, resolve it against the configured
                    # origin so a misconfigured ``next`` cannot pull us off-box.
                    next_parts = urllib.parse.urlsplit(nxt)
                    base_parts = urllib.parse.urlsplit(self.base_url)
                    if (next_parts.scheme, next_parts.netloc) == (
                        base_parts.scheme,
                        base_parts.netloc,
                    ):
                        cursor_path = nxt
                    else:
                        cursor_path = (
                            self.base_url
                            + (next_parts.path or path)
                            + (f"?{next_parts.query}" if next_parts.query else "")
                        )
                elif nxt.startswith("/"):
                    # Origin-relative URL against the configured origin only,
                    # never a caller-supplied or response-supplied external URL.
                    origin = self.base_url.split("/api", 1)[0]
                    cursor_path = origin + nxt
                else:
                    # Assume a relative path resolved against the API base.
                    cursor_path = self.base_url + (nxt if nxt.startswith("/") else "/" + nxt)
            else:
                break

        return collected

    def _bytes(self, method: str, path: str, max_bytes: int = MAX_MEDIA_BYTES):
        """Fetch binary media bounded by ``max_bytes``, validating the MIME.

        Only raster image types in ``ALLOWED_IMAGE_MIMES`` are accepted. When
        the response declares a Content-Type it must be on the allowlist and the
        declared type must match the content we sniff; a declared ``image/*``
        that is really something else (SVG, a mislabelled file) is rejected.
        When no Content-Type is declared the content is sniffed and must be a
        known raster. The response is always closed, on success or after an
        error.
        """
        url = self._url(path)
        req = urllib.request.Request(
            url,
            headers={**self._headers(), "Accept": "*/*"},
            method=method,
        )
        resp = self._open(req)
        try:
            raw_mime = resp.headers.get("Content-Type", "")
            declared = raw_mime.split(";")[0].strip().lower()
            if declared and declared not in ALLOWED_IMAGE_MIMES:
                raise MediaError(f"Unsupported image MIME {declared!r}")

            size_declared = resp.headers.get("Content-Length")
            if size_declared:
                try:
                    if int(size_declared) > max_bytes:
                        raise MediaError(
                            f"Media exceeds {max_bytes} bytes (declared {size_declared})"
                        )
                except ValueError:
                    pass

            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(_MEDIA_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise MediaError(f"Media exceeds {max_bytes} bytes")
                chunks.append(chunk)

            data = b"".join(chunks)
            if not data:
                raise MediaError("Empty media response")

            if declared:
                # Declared type is on the allowlist; the content must actually
                # be that raster. _sniff_mime raises for an unrecognizable body.
                sniffed = self._sniff_mime(data)
                if sniffed != declared:
                    raise MediaError(
                        f"Declared MIME {declared!r} does not match content ({sniffed!r})"
                    )
                mime = declared
            else:
                # No declared type: only a sniffed raster is accepted.
                mime = self._sniff_mime(data)
                if mime not in ALLOWED_IMAGE_MIMES:
                    raise MediaError(f"Unsupported image MIME {mime!r}")

            return data, mime
        finally:
            resp.close()

    @staticmethod
    def _sniff_mime(data: bytes) -> str:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            return "image/webp"
        raise MediaError("Could not determine image MIME from content")

    # -- helper indexes ---------------------------------------------------

    def _assignment_map(self) -> dict[tuple[int, int, int], int]:
        """Authoritative ``{(printer, ams, tray): spool_id}`` from the upstream.

        Fails closed: any upstream failure (auth, 5xx, transport, malformed)
        propagates so a placement never proceeds on stale/unknown slot data.
        """
        rows = self._get_all("GET", "/inventory/assignments")
        mapping: dict[tuple[int, int, int], int] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            pid = _coerce_int(row.get("printer_id"), "assignment.printer_id")
            ams_id = _coerce_int(row.get("ams_id"), "assignment.ams_id")
            tray_id = _coerce_int(row.get("tray_id"), "assignment.tray_id")
            spool_id = _coerce_int(row.get("spool_id"), "assignment.spool_id")
            if None in (pid, ams_id, tray_id, spool_id):
                continue
            mapping[(pid, ams_id, tray_id)] = spool_id
        return mapping

    def _try_assignments(self) -> dict[tuple[int, int, int], int]:
        """Best-effort ``_assignment_map`` for read-only display. Never raises.

        Slot identity is authoritative: a spool is shown in a slot only when an
        assignment row exists for that exact printer/AMS/tray. If the API key
        cannot read ``inventory:view_assignments`` we treat it as "no data" and
        show every slot as empty rather than guessing from RFID/UUIDs.
        """
        try:
            return self._assignment_map()
        except BambuddyError:
            return {}

    def _get_prior_slots(self, spool_id: int) -> list[tuple[int, int, int]]:
        """Slots currently holding ``spool_id``, from an authoritative read.

        Used to make placement exclusive: a spool must never stay assigned to a
        slot while it is put in a bin (or into another slot) elsewhere.
        """
        slots: list[tuple[int, int, int]] = []
        for (pid, ams_id, tray_id), sid in self._assignment_map().items():
            if sid == spool_id:
                slots.append((pid, ams_id, tray_id))
        return slots

    @staticmethod
    def _slot_spool_id(
        printer_id: int,
        ams_id: int,
        slot_id: int,
        assignments: dict[tuple[int, int, int], int],
    ) -> int | None:
        """Return the spool id assigned to a slot, or None when not assigned.

        Consults only the native assignments table keyed by printer/AMS/tray.
        No NFC/RFID tag or tray-UUID matching: a spool that only shares a UUID
        or tag UID with a tray but has no assignment row stays unknown (None).
        """
        return assignments.get((printer_id, ams_id, slot_id))

    # -- rack / external tray identity ------------------------------------

    @staticmethod
    def _is_rack_model(model) -> bool:
        """Whether a printer model is an H3C / N10 rack printer.

        The H3C reports its rack AMS 3H as unit 32 and uses per-hotend external
        inputs; the N10 (and its module type ``n10a``) are the same rack family.
        Model names are matched by prefix so "H3C" and "H3C Pro" both count.
        """
        if not isinstance(model, str) or not model.strip():
            return False
        m = model.strip().upper()
        return m.startswith("H3C") or m.startswith("N10")

    @staticmethod
    def _external_slot_index(global_id: int) -> int | None:
        """The assignment tray id an external global id is stored under.

        Global 254 -> 0, 255 -> 1, and the rack ports 247-253 -> 2-8 (``id - 245``).
        None for anything else, which the caller must ignore.
        """
        if global_id in (EXTERNAL_DEPUTY_ID, EXTERNAL_MAIN_ID):
            return global_id - EXTERNAL_DEPUTY_ID
        if RACK_EXTERNAL_MIN <= global_id <= RACK_EXTERNAL_MAX:
            return global_id - RACK_EXTERNAL_MIN + 2
        return None

    @staticmethod
    def _external_position(global_id: int) -> int:
        """The 1-based rack physical position an external port feeds: ``256 - id``.

        Never derived from the assignment tray id: the storage coordinate (via
        ``external_slot_index``) and the hotend-facing position are unrelated.
        """
        return 256 - global_id

    def _printer_is_rack(self, model, raw_ams, raw_vt) -> bool:
        """Whether a printer is a rack printer by model, unit 32 or wider vt ids.

        A rack printer is recognised when its model is H3C/N10, when it reports
        the rack AMS 3H unit (id 32), or when its virtual tray carries a wider
        external id (247-253). Any one signal is enough.
        """
        if self._is_rack_model(model):
            return True
        if isinstance(raw_ams, list):
            for unit in raw_ams:
                if isinstance(unit, dict) and _coerce_int(unit.get("id"), "ams.id") == RACK_AMS_ID:
                    return True
        if isinstance(raw_vt, list):
            for vt in raw_vt:
                if not isinstance(vt, dict):
                    continue
                gid = _coerce_int(vt.get("id"), "vt.id")
                if gid is not None and RACK_EXTERNAL_MIN <= gid <= RACK_EXTERNAL_MAX:
                    return True
        return False

    @staticmethod
    def _external_slot_present(exists, name: str, spool_id: int | None) -> bool:
        """Whether an external slot carries filament or a known assignment.

        The upstream serialises ``vt_tray`` without an ``exists`` flag and reports
        an empty placeholder for the unused ports (``tray_type`` ``""``, colour
        ``00000000``, ``remain`` -1, ``exists`` null), so presence is never inferred
        from a colour alone and never from a tag uid. A slot is only present when
        it is explicitly ``exists:true``, when it names a material/sub-brand, or
        when it has a known manual assignment. An explicit ``exists:false`` is
        ignored: it neither adds nor removes presence when a material is set.
        """
        if exists is True:
            return True
        if isinstance(name, str) and name.strip():
            return True
        return spool_id is not None

    def _external_slots(self, printer_id: int, vt_tray, assignments, rack: bool) -> list[dict]:
        """The synthesised external unit's slots from ``status.vt_tray``.

        Each slot carries the assignment ``slot``, a 1-based ``position`` (rack
        only; None on a regular printer, which only ever has the generic 254/255
        inputs), and the presence/name/colour/spool id. On a rack the ports at
        physical positions 2 and 4 (input ids 254 and 252) are AMS-only, and the
        unused placeholder ports are dropped, so the synthesised unit only advertises
        real bypass paths and the facade validation rejects a write to a port with
        no bypass. A regular printer keeps its reported empty external inputs (the
        254/255 pair) so an empty external spool port stays assignable.
        """
        slots: list[dict] = []
        if not isinstance(vt_tray, list):
            return slots
        for vt in vt_tray:
            if not isinstance(vt, dict):
                continue
            gid = _coerce_int(vt.get("id"), "vt.id")
            slot_index = self._external_slot_index(gid) if gid is not None else None
            if slot_index is None:
                continue
            position = self._external_position(gid) if rack else None
            if rack and position in NO_BYPASS_POSITIONS:
                continue
            exists = vt.get("exists")
            name = str(vt.get("tray_sub_brands") or vt.get("tray_type") or "").strip()
            spool_id = self._slot_spool_id(printer_id, EXTERNAL_AMS_ID, slot_index, assignments)
            if rack and not self._external_slot_present(exists, name, spool_id):
                continue
            slots.append(
                {
                    "slot": slot_index,
                    "position": position,
                    "exists": exists,
                    "name": name,
                    "color": _normalize_hex_color(vt.get("tray_color")),
                    "spoolId": spool_id,
                }
            )
        slots.sort(key=lambda s: s["slot"])
        return slots

    # -- public interface ------------------------------------------------

    def state(self) -> dict:
        """Read the full kiosk state from the upstream.

        Returns ``{"printers": [...], "spools": [...], "locations": [...]}``.
        """
        printers = self._json("GET", "/printers/")
        if not isinstance(printers, list):
            raise UnavailableError("Upstream returned an unexpected printers payload")
        printers = [p for p in printers if isinstance(p, dict) and self._allowed_printer_id(p) is not None]

        spools = self._get_all("GET", "/inventory/spools")
        locations = self._get_all("GET", "/inventory/locations")
        assignments = self._try_assignments()

        out_printers = []
        for printer in printers:
            pid = self._allowed_printer_id(printer)
            assert pid is not None
            status = self._json("GET", f"/printers/{pid}/status")
            if not isinstance(status, dict):
                raise UnavailableError(f"Upstream returned an unexpected status payload for printer {pid}")
            out_printers.append(self._build_printer(printer, status, assignments))

        return {
            "printers": out_printers,
            "spools": [self._build_spool(s) for s in spools if isinstance(s, dict)],
            "locations": [
                self._build_location(loc) for loc in locations if isinstance(loc, dict) and loc.get("id") is not None
            ],
        }

    def create_spool(self, spool: dict) -> int:
        """Create a spool and return its numeric id.

        The kiosk passes ``{name, material, color, weight, brand?, colorName?}``.
        When ``brand`` is supplied it is stored as the upstream brand; when it is
        absent the legacy behaviour is kept and ``name`` is stored as the brand.
        ``material`` is stored as the material, ``color`` as the RGBA swatch,
        ``weight`` as the label (nominal) weight and, when supplied, ``colorName``
        as the upstream ``color_name``. We never write a used weight: a fresh spool
        starts empty, so its remaining weight equals the label weight.
        """
        material = str(spool.get("material") or "").strip()
        if not material:
            raise ValueError("material is required to create a spool")

        # Brand: prefer an explicit brand; only fall back to the name (today's
        # behaviour) when no brand was supplied.
        brand = str(spool.get("brand") or "").strip() or None
        if not brand:
            brand = str(spool.get("name") or "").strip() or None

        color_name = str(spool.get("colorName") or "").strip() or None

        rgba = _color_to_rgba(spool.get("color"))
        weight = _coerce_int(spool.get("weight"), "spool.weight")
        label_weight = weight if (weight is not None and weight > 0) else 1000

        payload: dict[str, Any] = {
            "material": material,
            "label_weight": label_weight,
        }
        if brand:
            payload["brand"] = brand
        if color_name:
            payload["color_name"] = color_name
        if rgba:
            payload["rgba"] = rgba

        response = self._json("POST", "/inventory/spools", payload)
        if not isinstance(response, dict) or response.get("id") is None:
            raise UnavailableError("Upstream did not return the created spool id")
        return int(response["id"])

    def assign(self, destination: dict) -> None:
        """Place a spool exclusively at a bin or into a printer AMS slot.

        ``{"spoolId": ..., "locationId": ...}`` puts the spool in a storage bin
        and clears any prior AMS slot it occupied. ``{"spoolId": ...,
        "printerId": ..., "amsId": ..., "slot": ...}`` assigns the spool to a
        slot and clears any stale bin. Placement is exclusive: because upstream's
        storage PATCH and assignment rows are independent, a spool would
        otherwise appear in two places at once. Neither path mutates the spool
        weight. Concurrent placements are serialised per process.
        """
        spool_id = _coerce_int(destination.get("spoolId"), "assign.spoolId")
        if spool_id is None:
            raise ValueError("spoolId is required to assign a spool")

        if "locationId" in destination and destination.get("locationId") is not None:
            location_id = _coerce_int(destination.get("locationId"), "assign.locationId")
            if location_id is None:
                raise ValueError("locationId must be a positive integer")
            with _PLACEMENT_LOCK:
                self._assign_bin(spool_id, location_id)
            return

        printer_id = _coerce_int(destination.get("printerId"), "assign.printerId")
        ams_id = _coerce_int(destination.get("amsId"), "assign.amsId")
        slot = _coerce_int(destination.get("slot"), "assign.slot")
        if None in (printer_id, ams_id, slot):
            raise ValueError("printerId, amsId and slot are required for a slot assignment")

        with _PLACEMENT_LOCK:
            self._assign_slot(spool_id, printer_id, ams_id, slot)

    def _assign_bin(self, spool_id: int, location_id: int) -> None:
        """Put a spool in a storage bin, removing it from any AMS slot first.

        Reads the assignments authoritatively before any write (fail closed),
        rejects when a prior slot is outside PRINTER_IDS, PATCHes the bin, then
        deletes each prior slot only after re-confirming it still holds this
        spool. A failure cleaning up a slot is reported as a partial outcome.
        """
        prior = self._get_prior_slots(spool_id)
        for pid, _ams, _tray in prior:
            self._ensure_printer_allowed(pid)

        # Place the spool in the bin first.
        self._json("PATCH", f"/inventory/spools/{spool_id}", {"location_id": location_id})

        # Cleanup is guarded: re-read authoritatively (the slots may have been
        # reassigned since the first read, e.g. by a concurrent AMS change).
        try:
            fresh = self._assignment_map()
        except BambuddyError as exc:
            raise PlacementCleanupError(
                f"Bin {location_id} set but could not re-read assignments to clear slot(s): {exc}"
            ) from exc

        failed: list[tuple[int, int, int]] = []
        for pid, ams_id, tray_id in prior:
            if self.printer_ids is not None and pid not in self.printer_ids:
                continue
            if fresh.get((pid, ams_id, tray_id)) != spool_id:
                # This slot no longer holds the spool we moved; leave it alone.
                continue
            try:
                self._json("DELETE", f"/inventory/assignments/{pid}/{ams_id}/{tray_id}")
            except NotFoundError:
                # Already gone -- the slot is free either way.
                continue
            except BambuddyError:
                failed.append((pid, ams_id, tray_id))

        if failed:
            slots = ", ".join(f"printer {p} AMS{a}-T{t}" for p, a, t in failed)
            raise PlacementCleanupError(f"Bin {location_id} set but could not clear slot(s): {slots}")

    def _assign_slot(self, spool_id: int, printer_id: int, ams_id: int, slot: int) -> None:
        """Assign a spool to an AMS slot, clearing any stale bin.

        Destination and any prior slot must be inside the PRINTER_IDS filter.
        The assignment uses ``move`` so the spool leaves its other slots; then
        the storage bin is cleared (``location_id``/``storage_location`` to null)
        without touching the spool weight.
        """
        self._ensure_printer_allowed(printer_id)
        for pid, _ams, _tray in self._get_prior_slots(spool_id):
            self._ensure_printer_allowed(pid)

        self._json(
            "POST",
            "/inventory/assignments",
            {
                "spool_id": spool_id,
                "printer_id": printer_id,
                "ams_id": ams_id,
                "tray_id": slot,
                "move": True,
            },
        )
        # Clear a stale bin; never write a weight here.
        self._json(
            "PATCH",
            f"/inventory/spools/{spool_id}",
            {"location_id": None, "storage_location": None},
        )

    def thumbnail(self, printer_id: int):
        """Fetch the current print thumbnail for a printer.

        Returns ``(bytes, mime)``. The upstream ``/printers/{id}/cover``
        endpoint serves the active print's extracted cover (PNG); it is only
        meaningful while a job is running or paused, and 404s otherwise.
        """
        pid = _coerce_int(printer_id, "thumbnail.printer_id")
        if pid is None:
            raise ValueError("printer_id is required")
        self._ensure_printer_allowed(pid)
        return self._bytes("GET", f"/printers/{pid}/cover")

    # -- response shaping -------------------------------------------------

    def _build_printer(self, printer: dict, status: dict, assignments) -> dict:
        pid = _allowed_id = self._allowed_printer_id(printer)
        assert _allowed_id is not None and pid is not None

        state = status.get("state")
        connected = status.get("connected")
        if not isinstance(state, str) or not state:
            status_text = "offline" if connected is False else "idle"
        else:
            status_text = state

        job = status.get("current_print") or status.get("subtask_name") or status.get("gcode_file")
        if not isinstance(job, str) or not job.strip():
            job = None

        progress = status.get("progress")
        if progress is not None:
            try:
                progress = max(0.0, min(100.0, float(progress)))
            except (TypeError, ValueError):
                progress = None

        active = state in ("RUNNING", "PAUSE")
        # ``cover_url`` is only populated by the upstream for a running/paused
        # print, so it is the authority for whether a cover image exists. We
        # expose our own kiosk route, never the raw upstream URL.
        cover_available = bool(status.get("cover_url"))
        thumbnail = f"/api/printers/{pid}/thumbnail" if (active and cover_available) else None

        model = printer.get("model")
        if not model:
            model = status.get("model")

        raw_ams = status.get("ams")
        raw_vt = status.get("vt_tray")
        rack = self._printer_is_rack(model, raw_ams, raw_vt)

        ams = []
        if isinstance(raw_ams, list):
            for unit in raw_ams:
                if not isinstance(unit, dict):
                    continue
                ams_id = _coerce_int(unit.get("id"), "ams.id")
                if ams_id is None:
                    continue
                is_rack_unit = ams_id == RACK_AMS_ID
                slots = []
                raw_trays = unit.get("tray")
                if isinstance(raw_trays, list):
                    for tray in raw_trays:
                        if not isinstance(tray, dict):
                            continue
                        slot_id = _coerce_int(tray.get("id"), "tray.id")
                        if slot_id is None:
                            continue
                        slots.append(
                            {
                                "slot": slot_id,
                                "position": None,
                                "exists": tray.get("exists"),
                                "name": str(tray.get("tray_sub_brands") or tray.get("tray_type") or "").strip(),
                                "color": _normalize_hex_color(tray.get("tray_color")),
                                "spoolId": self._slot_spool_id(pid, ams_id, slot_id, assignments),
                            }
                        )
                slots.sort(key=lambda s: s["slot"])
                ams_name = "AMS 3H" if is_rack_unit else str(unit.get("serial_number") or f"AMS {ams_id}")
                ams_unit = {"id": ams_id, "name": ams_name, "slots": slots}
                if is_rack_unit:
                    ams_unit["layout"] = RACK_LAYOUT
                ams.append(ams_unit)

        external_slots = self._external_slots(pid, raw_vt, assignments, rack)
        if external_slots:
            ams.append(
                {
                    "id": EXTERNAL_AMS_ID,
                    "name": "External",
                    "layout": EXTERNAL_LAYOUT,
                    "slots": external_slots,
                }
            )

        return {
            "id": pid,
            "name": printer.get("name") or "",
            "model": model,
            "status": status_text,
            "job": job,
            "progress": progress,
            "thumbnail": thumbnail,
            "ams": ams,
        }

    def _build_spool(self, row: dict) -> dict:
        spool_id = _coerce_int(row.get("id"), "spool.id")
        brand = row.get("brand")
        if not isinstance(brand, str) or not brand.strip():
            brand = None
        else:
            brand = brand.strip()
        color_name = row.get("color_name")
        if not isinstance(color_name, str) or not color_name.strip():
            color_name = None
        else:
            color_name = color_name.strip()
        if spool_id is None:
            # Defensive: skip rows without an id rather than emitting None keys.
            return {
                "id": None,
                "name": _spool_title(row),
                "brand": brand,
                "material": str(row.get("material") or ""),
                "colorName": color_name,
                "color": _normalize_hex_color(row.get("rgba")) or _normalize_hex_color(row.get("color_name")),
                "location": None,
            }
        color = _normalize_hex_color(row.get("rgba"))
        if color is None:
            color = _normalize_hex_color(row.get("color_name"))
        return {
            "id": spool_id,
            "name": _spool_title(row),
            "brand": brand,
            "material": str(row.get("material") or ""),
            "colorName": color_name,
            "color": color,
            "location": row.get("storage_location") or None,
        }

    def _build_location(self, row: dict) -> dict:
        return {
            "id": _coerce_int(row.get("id"), "location.id"),
            "name": row.get("name") or "",
        }
