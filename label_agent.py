"""Authenticated, serializing USB B1 label agent for the bambuddy kiosk.

Exposes a Flask app (``label_agent:app``) with a single endpoint:

    POST /print
        Authorization: Bearer <LABEL_AGENT_TOKEN>
        {"kind": "spool"|"location", "id": <positive int|digit string>, "name": "<text>"}

The endpoint renders a 320x240 1-bit PNG containing a QR code for
``bambuddy-kiosk:{kind}:{id}`` plus bounded human-readable text, then hands it to
the configured print driver (the legacy niimprintx CLI, or the opt-in Niimblue
USB B1 CLI) without conflating transport failures with successes.

Security posture:
  * Auth is required and fails closed. The bearer token is compared in constant
    time (``hmac.compare_digest``).
  * Request bodies and individual fields are bounded.
  * The rendered PNG is written to a private temp directory and removed after the
    print; the token is never logged, and raw driver output is discarded.
  * Prints are serialized with a non-blocking lock (gunicorn runs 1 worker, 2
    threads): a request that arrives while a print is in flight gets an immediate
    409 (printer busy) instead of waiting behind a potentially long job.
"""

from __future__ import annotations

import hmac
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading

import qrcode
from flask import Flask, jsonify, request
from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------------------
# Configuration (all read from the environment at call time; no secrets logged)
# ---------------------------------------------------------------------------

VALID_KINDS = ("spool", "location")

# Rendering constants.
IMAGE_WIDTH = 320
IMAGE_HEIGHT = 240
QUIET_ZONE_MODULES = 4            # quiet zone >= 4 modules (enforced via border)
TEXT_BAND_HEIGHT = 36             # reserved height at the bottom for the name (location labels)
SPOOL_TEXT_BAND_HEIGHT = 44       # taller band for the bold spool name
QR_REGION_TOP_MARGIN = 0
TEXT_FONT_SIZE = 22               # location label name size (unchanged legacy layout)
SPOOL_NAME_FONT_SIZE = 28         # bold spool band name size

# Spool layout: QR pinned to the left with a quiet zone of exactly
# QUIET_ZONE_MODULES module widths, big id number in a circle at the right.
SPOOL_QR_MAX_SCALE = 6            # cap the module scale so the QR stays compact
SPOOL_QR_CIRCLE_GAP = 8           # minimum white gap between QR block and circle
SPOOL_BAND_GAP_TOP = 4            # white gap between the circle region and the band
SPOOL_CIRCLE_RIGHT_MARGIN = 4     # white margin between circle and the right edge
SPOOL_CIRCLE_STROKE_WIDTH = 4     # circle outline width (px)
SPOOL_CIRCLE_TEXT_PAD = 4         # min white gap between the digits and the ring
SPOOL_NUMBER_MIN_FONT_SIZE = 8    # font search floor; always fits the circle
SPOOL_BAND_TEXT_INSET = 8         # side padding for the band name

# Input bounds.
MAX_NAME_CHARS = 60               # hard cap on the stored/rendered name
MAX_ID = 2_147_483_647             # cap on the spool/location id (10 digits)
MAX_CONTENT_LENGTH = 8 * 1024      # hard cap on the request body
MAX_TEXT_WIDTH = IMAGE_WIDTH - 16  # pixels available for the name before wrap

# niimprintx invocation.
DEFAULT_PRINT_TIMEOUT_SECONDS = 30
MIN_PRINT_TIMEOUT_SECONDS = 1
MAX_PRINT_TIMEOUT_SECONDS = 60
MODEL_FLAG = "b1"
CONNECTION_FLAG = "usb"
DENSITY_FLAG = "5"                 # niimprintx density 1-5; fixed at 5 per spec

# Print driver selection. Unset (or 'niimprintx') keeps the legacy niimprintx
# driver exactly as before; 'niimblue' opts into the Niimblue USB B1 CLI. Any
# other value fails with a fixed configuration error.
DEFAULT_DRIVER = "niimprintx"
VALID_DRIVERS = ("niimprintx", "niimblue")

# Niimblue invocation (opt-in via LABEL_DRIVER=niimblue). The label paper size
# is fixed at the rendering resolution (320x240), so they are always in sync.
NIIMBLUE_PRINT_TASK = "B1"
NIIMBLUE_PRINT_DIRECTION = "top"
NIIMBLUE_LABEL_WIDTH = str(IMAGE_WIDTH)    # "320"
NIIMBLUE_LABEL_HEIGHT = str(IMAGE_HEIGHT)  # "240"

# Sanitized, fixed HTTP error messages. Raw driver output and Python exception
# text are never echoed to the client, so no secrets embedded in those strings
# can leak into the API response.
ERR_AUTH = "missing or invalid authorization"
ERR_NOT_CONFIGURED = "server token not configured"
ERR_BAD_JSON = "request body must be valid JSON"
ERR_RENDER = "render failed"
ERR_TIMEOUT = "print timed out"
ERR_PRINT = "print failed"
ERR_BUSY = "printer busy"
ERR_DRIVER = "LABEL_DRIVER must be 'niimprintx' or 'niimblue'"

# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH

# Serializes prints. gunicorn --workers 1 --threads 2 means up to two request
# threads can reach a print concurrently; this lock forces strictly sequential,
# non-overlapping device access. It is acquired non-blocking so a request that
# cannot get the device immediately reports 409 instead of queueing.
_PRINT_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def _bearer_token(auth_header: str | None) -> str | None:
    """Return the token from an ``Authorization: Bearer <token>`` header, or None."""
    if not auth_header:
        return None
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _token_is_valid(provided: str | None, expected: str) -> bool:
    """Constant-time comparison. Fails closed when ``expected`` is empty."""
    if not expected:
        return False
    if not provided:
        return False
    # compare_digest on str requires ASCII; tokens are expected to be ASCII. It
    # returns False for differing lengths without early content comparison, and
    # never leaks the content of longer common prefixes otherwise.
    try:
        return hmac.compare_digest(provided, expected)
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

class PayloadError(ValueError):
    """Raised when the request body does not satisfy the label schema."""


class PrinterBusy(Exception):
    """Raised when a print is requested during an in-flight print."""


def _parse_positive_id(raw_id) -> int:
    """Return a positive integer id, accepting a JSON number or a digit string."""
    if isinstance(raw_id, bool):
        raise PayloadError("id must be a positive integer")
    if isinstance(raw_id, int):
        value = raw_id
    elif isinstance(raw_id, str):
        text = raw_id.strip()
        if not text.isdigit():
            raise PayloadError("id must be a positive integer (digits)")
        value = int(text)
    else:
        raise PayloadError("id must be a positive integer (number or string)")
    if value < 1:
        raise PayloadError("id must be a positive integer (>= 1)")
    if value > MAX_ID:
        raise PayloadError(f"id must be <= {MAX_ID}")
    return value


def _validate_payload(payload) -> tuple[str, int, str]:
    """Validate and normalize the request body.

    Returns ``(kind, id, name)`` or raises :class:`PayloadError`.
    """
    if not isinstance(payload, dict):
        raise PayloadError("request body must be a JSON object")

    kind = payload.get("kind")
    if kind not in VALID_KINDS:
        raise PayloadError("kind must be 'spool' or 'location'")

    ident = _parse_positive_id(payload.get("id"))

    name = payload.get("name")
    if name is None or not isinstance(name, str):
        raise PayloadError("name must be a string")
    name = name.strip()
    if len(name) > MAX_NAME_CHARS:
        name = name[:MAX_NAME_CHARS]

    return kind, ident, name


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _truncate_to_fit(font: ImageFont.ImageFont, text: str, max_width: int) -> str:
    """Truncate ``text`` (with a trailing ellipsis) so it fits ``max_width``."""
    if font.getlength(text) <= max_width:
        return text
    ellipsis = "..."
    # Use an integer-pixel-greedy loop; the text is bounded to MAX_NAME_CHARS.
    available = max_width - font.getlength(ellipsis)
    if available <= 0:
        return ellipsis
    for length in range(len(text), 0, -1):
        candidate = text[:length]
        if font.getlength(candidate) <= available:
            return candidate + ellipsis
    return ellipsis


def _qr_matrix(content: str) -> list[list[bool]]:
    """Build the QR module matrix for ``content`` (module scale 1, border 4).

    The border is QUIET_ZONE_MODULES on every side, so ``len(matrix)`` counts
    the quiet zone and the payload modules together.
    """
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=1,
        border=QUIET_ZONE_MODULES,
    )
    qr.add_data(content)
    qr.make(fit=True)
    return qr.get_matrix()


# Bold face for the spool number and band name. Resolved once and cached; the
# first existing candidate path wins, otherwise the bitmap default font is
# drawn with a 1px stroke in the same fill to fake the bold weight.
BOLD_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)
_BOLD_FONT_PATH: str | None = None
_BOLD_FONT_LOOKUP_DONE = False


def _bold_font_path() -> str | None:
    """Return the first existing bold TTF path, or None when none is installed."""
    global _BOLD_FONT_PATH, _BOLD_FONT_LOOKUP_DONE
    if not _BOLD_FONT_LOOKUP_DONE:
        for candidate in BOLD_FONT_CANDIDATES:
            if os.path.exists(candidate):
                _BOLD_FONT_PATH = candidate
                break
        _BOLD_FONT_LOOKUP_DONE = True
    return _BOLD_FONT_PATH


def _bold_font(size: int) -> ImageFont.FreeTypeFont:
    """Load the cached bold face at ``size`` (real TTF or faked-bold default)."""
    path = _bold_font_path()
    if path:
        return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)


def _number_ink_halfextent(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont
) -> int:
    """Half-extent of the ink bounding box used to size the enclosing circle.

    Uses ``textbbox`` so the value covers the antialiased glyph extents; the
    fake-bold fallback draws with ``stroke_width=1`` in the same fill, which
    stays inside that box, so a single bound is safe for both font kinds.
    """
    box = draw.textbbox((0, 0), text, font=font, anchor="mm")
    return max(box[2] - box[0], box[3] - box[1]) // 2


def layout_spool(qr_module_count: int, ident: int) -> dict:
    """Compute the spool-label geometry from the QR module count and the id.

    Returns a dict with the QR placement (``qr_scale``, ``qr_left``,
    ``qr_top``, ``qr_pixels``), the circle (``center_x``, ``center_y``,
    ``radius``) and the band top (``band_top``, ``band_height``). The QR block
    (including its quiet zone) is pinned to the left with a quiet zone of
    exactly ``QUIET_ZONE_MODULES`` module widths; the circle is centered in
    the remaining width. Neither overlaps the other or the bottom band.
    """
    band_top = IMAGE_HEIGHT - SPOOL_TEXT_BAND_HEIGHT
    region_height = band_top - SPOOL_BAND_GAP_TOP

    # Integral module scale: keep a quiet zone of QUIET_ZONE_MODULES module
    # widths on both sides of the QR block and never cross the band.
    width_limit = IMAGE_WIDTH - 2 * QUIET_ZONE_MODULES
    scale = min(width_limit // qr_module_count, region_height // qr_module_count, SPOOL_QR_MAX_SCALE)
    if scale < 1:
        scale = 1
    qr_pixels = qr_module_count * scale
    # Exactly QUIET_ZONE_MODULES module widths of white before the first QR
    # module column.
    qr_left = QUIET_ZONE_MODULES * scale
    qr_top = (region_height - qr_pixels) // 2

    center_x = (qr_left + qr_pixels + IMAGE_WIDTH - SPOOL_CIRCLE_RIGHT_MARGIN) // 2
    center_y = region_height // 2
    radius_limit = min(
        center_x - (qr_left + qr_pixels + SPOOL_QR_CIRCLE_GAP),
        (IMAGE_WIDTH - SPOOL_CIRCLE_RIGHT_MARGIN) - center_x,
        center_y,
        region_height - 1 - center_y,
    )
    return {
        "qr_scale": scale,
        "qr_left": qr_left,
        "qr_top": qr_top,
        "qr_pixels": qr_pixels,
        "center_x": center_x,
        "center_y": center_y,
        "radius_limit": max(1, radius_limit),
        "band_top": band_top,
        "band_height": SPOOL_TEXT_BAND_HEIGHT,
    }


def _draw_spool_number_circle(
    draw: ImageDraw.ImageDraw, ident: int, layout: dict
) -> None:
    """Draw the id number inside a bold circle outline, sized to fit.

    The circle radius is as large as the geometry allows; the font starts
    large and shrinks until the ink bounding box fits inside the inner ring
    with a fixed white padding. Never overflows the ring for any id width.
    """
    center_x = layout["center_x"]
    center_y = layout["center_y"]
    radius_limit = layout["radius_limit"]
    digits = str(ident)
    pad = SPOOL_CIRCLE_TEXT_PAD
    stroke = SPOOL_CIRCLE_STROKE_WIDTH
    # Half-thickness of the ring stroke; the stroke spans ring_center +- outer.
    ring_outer = stroke // 2 + (1 if stroke % 2 else 0)

    # Ring center radius as large as the geometry allows. PIL centers the
    # stroke on the ellipse path, so a width-``stroke`` ring spans radii
    # ``R-stroke+1 .. R``: the ink must clear ``R-stroke`` by ``pad`` px:
    #   half + pad <= ring_center - stroke  and  ring_center + ring_outer <= limit
    ring_center = radius_limit - ring_outer
    font = None
    half = 0
    size = max(radius_limit, SPOOL_NUMBER_MIN_FONT_SIZE)
    while size >= SPOOL_NUMBER_MIN_FONT_SIZE:
        candidate = _bold_font(size)
        half = _number_ink_halfextent(draw, digits, candidate)
        if half + pad <= ring_center - stroke:
            font = candidate
            break
        size -= 1
    if font is None:
        size = SPOOL_NUMBER_MIN_FONT_SIZE
        font = _bold_font(size)
        half = _number_ink_halfextent(draw, digits, font)

    box = [
        center_x - ring_center,
        center_y - ring_center,
        center_x + ring_center,
        center_y + ring_center,
    ]
    draw.ellipse(box, outline=0, width=stroke)

    is_fake_bold = _bold_font_path() is None
    if is_fake_bold:
        draw.text(
            (center_x, center_y),
            digits,
            font=font,
            fill=0,
            anchor="mm",
            stroke_width=1,
            stroke_fill=0,
        )
    else:
        draw.text((center_x, center_y), digits, font=font, fill=0, anchor="mm")


def render_label_png(kind: str, ident: int, name: str) -> bytes:
    """Render a 320x240 1-bit white-background PNG.

    The QR code encodes ``bambuddy-kiosk:{kind}:{id}`` and is drawn with an
    integral (integer) pixel-per-module scale and a >= 4 module quiet zone.

    Location labels keep the legacy centered layout. Spool labels pin the QR
    to the left, draw the spool number in a bold circle to its right, and put
    the name in a solid black band with bold white text at the bottom.
    """
    data = f"bambuddy-kiosk:{kind}:{ident}"

    image = Image.new("1", (IMAGE_WIDTH, IMAGE_HEIGHT), 1)  # 1 = white
    draw = ImageDraw.Draw(image)

    if kind == "spool":
        _render_spool_label(draw, data, ident, name)
    else:
        _render_location_label(draw, data, name)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _render_location_label(draw: ImageDraw.ImageDraw, data: str, name: str) -> None:
    """Legacy centered layout (unchanged): centered QR + regular dark name."""
    matrix = _qr_matrix(data)
    module_count = len(matrix)

    # Integral module size. The QR may never overlap the text band.
    region_height = IMAGE_HEIGHT - TEXT_BAND_HEIGHT - QR_REGION_TOP_MARGIN
    scale = min(IMAGE_WIDTH // module_count, region_height // module_count)
    if scale < 1:
        scale = 1
    qr_pixels = module_count * scale

    left = (IMAGE_WIDTH - qr_pixels) // 2
    top = QR_REGION_TOP_MARGIN + (region_height - qr_pixels) // 2

    _blit_qr_modules(draw, matrix, left, top, scale)

    if name:
        font = ImageFont.load_default(size=TEXT_FONT_SIZE)
        fitted_name = _truncate_to_fit(font, name, MAX_TEXT_WIDTH)
        text_center_y = (IMAGE_HEIGHT - TEXT_BAND_HEIGHT) + (TEXT_BAND_HEIGHT // 2)
        draw.text(
            (IMAGE_WIDTH // 2, text_center_y),
            fitted_name,
            font=font,
            fill=0,
            anchor="mm",
        )


def _render_spool_label(draw: ImageDraw.ImageDraw, data: str, ident: int, name: str) -> None:
    """Spool layout: left QR, big id in a circle, black band with bold name."""
    matrix = _qr_matrix(data)
    module_count = len(matrix)

    layout = layout_spool(module_count, ident)
    _blit_qr_modules(
        draw, matrix, layout["qr_left"], layout["qr_top"], layout["qr_scale"]
    )

    _draw_spool_number_circle(draw, ident, layout)

    band_top = layout["band_top"]
    draw.rectangle(
        [0, band_top, IMAGE_WIDTH - 1, IMAGE_HEIGHT - 1],
        fill=0,  # solid black band
    )

    if name:
        font = _bold_font(SPOOL_NAME_FONT_SIZE)
        max_text_width = IMAGE_WIDTH - 2 * SPOOL_BAND_TEXT_INSET
        fitted_name = _truncate_to_fit(font, name, max_text_width)
        draw.text(
            (IMAGE_WIDTH // 2, band_top + SPOOL_TEXT_BAND_HEIGHT // 2),
            fitted_name,
            font=font,
            fill=1,  # white on the black band
            anchor="mm",
        )


def _blit_qr_modules(
    draw: ImageDraw.ImageDraw,
    matrix: list[list[bool]],
    left: int,
    top: int,
    scale: int,
) -> None:
    """Paint the dark QR modules as scale-by-scale black squares."""
    for row_index, row in enumerate(matrix):
        for col_index, is_dark in enumerate(row):
            if is_dark:
                x0 = left + col_index * scale
                y0 = top + row_index * scale
                draw.rectangle(
                    [x0, y0, x0 + scale - 1, y0 + scale - 1],
                    fill=0,  # 0 = black
                )


# ---------------------------------------------------------------------------
# print driver invocation
# ---------------------------------------------------------------------------

def _label_driver() -> str:
    """Return the configured print driver, validating ``LABEL_DRIVER``.

    Unset or empty means the legacy niimprintx driver, so existing installs are
    unaffected. Any value other than ``niimprintx`` or ``niimblue`` fails with a
    fixed configuration error (no raw value is echoed).
    """
    configured = os.environ.get("LABEL_DRIVER", "").strip()
    if not configured:
        return DEFAULT_DRIVER
    if configured not in VALID_DRIVERS:
        raise RuntimeError(ERR_DRIVER)
    return configured


def _niimprint_argv(image_path: str) -> list[str]:
    """Build the fixed argv used to invoke the niimprintx CLI.

    ``python SCRIPT -m b1 -c usb -a DEVICE -i FILE -d 5``
    """
    script = os.environ.get("NIIMPRINT_PATH", "")
    if not script or not os.path.isabs(script):
        raise RuntimeError("NIIMPRINT_PATH must be an absolute path to the niimprintx CLI script")

    device = os.environ.get("NIIMBOT_DEVICE", "")
    if not device:
        raise RuntimeError("NIIMBOT_DEVICE must be set to a stable serial device path")

    interpreter = os.environ.get("NIIMPRINT_PYTHON") or sys.executable

    return [
        interpreter,
        script,
        "-m", MODEL_FLAG,
        "-c", CONNECTION_FLAG,
        "-a", device,
        "-i", image_path,
        "-d", DENSITY_FLAG,
    ]


def _niimblue_argv(image_path: str) -> list[str]:
    """Build the fixed argv used to invoke the Niimblue USB B1 CLI.

    ``NIIMBLUE_CLI print --transport serial --address DEVICE --print-task B1
    --print-direction top --label-width 320 --label-height 240 FILE``

    ``NIIMBLUE_CLI`` must be an absolute path to the niimblue CLI and the device
    must be a stable serial device path, matching the legacy validation style.
    """
    cli = os.environ.get("NIIMBLUE_CLI", "")
    if not cli or not os.path.isabs(cli):
        raise RuntimeError("NIIMBLUE_CLI must be an absolute path to the niimblue CLI")

    device = os.environ.get("NIIMBOT_DEVICE", "")
    if not device:
        raise RuntimeError("NIIMBOT_DEVICE must be set to a stable serial device path")

    return [
        cli,
        "print",
        "--transport", "serial",
        "--address", device,
        "--print-task", NIIMBLUE_PRINT_TASK,
        "--print-direction", NIIMBLUE_PRINT_DIRECTION,
        "--label-width", NIIMBLUE_LABEL_WIDTH,
        "--label-height", NIIMBLUE_LABEL_HEIGHT,
        image_path,
    ]


def _print_argv(image_path: str) -> list[str]:
    """Build the argv for the configured print driver.

    Dispatches on ``LABEL_DRIVER``; an unsupported value raises a fixed
    :class:`RuntimeError` configuration error.
    """
    driver = _label_driver()
    if driver == "niimblue":
        return _niimblue_argv(image_path)
    return _niimprint_argv(image_path)


def _print_timeout() -> int:
    """Return the configured print timeout, clamped to the sane 1..60 second range."""
    configured = os.environ.get("LABEL_AGENT_PRINT_TIMEOUT", "")
    if not configured.strip():
        return DEFAULT_PRINT_TIMEOUT_SECONDS
    try:
        value = int(configured.strip())
    except ValueError:
        return DEFAULT_PRINT_TIMEOUT_SECONDS
    return max(MIN_PRINT_TIMEOUT_SECONDS, min(MAX_PRINT_TIMEOUT_SECONDS, value))


def _print_label(png_bytes: bytes) -> None:
    """Write ``png_bytes`` to a secure temp file and run the driver once.

    The configured print driver is selected by ``LABEL_DRIVER`` (see
    :func:`_label_driver`); an unsupported value or a bad driver path/device
    config fails with a fixed configuration error before any device access.

    The lock is acquired non-blocking: if another print is already in flight a
    :class:`PrinterBusy` is raised immediately rather than waiting behind a
    potentially long job. Raises on any failure (non-zero exit, timeout, or unable
    to launch) and never returns normally unless the subprocess exited 0.
    """
    driver = _label_driver()
    if driver == "niimblue":
        cli = os.environ.get("NIIMBLUE_CLI", "")
        if not cli or not os.path.isabs(cli):
            raise RuntimeError("NIIMBLUE_CLI must be an absolute path to the niimblue CLI")
    else:
        script = os.environ.get("NIIMPRINT_PATH", "")
        if not script or not os.path.isabs(script):
            raise RuntimeError("NIIMPRINT_PATH must be an absolute path to the niimprintx CLI script")
    device = os.environ.get("NIIMBOT_DEVICE", "")
    if not device:
        raise RuntimeError("NIIMBOT_DEVICE must be set to a stable serial device path")

    timeout = _print_timeout()

    # Private temp dir (mode 0o700 by default) so the rendered label is not
    # readable by other users and is cleaned up unconditionally.
    tmp_dir = tempfile.mkdtemp(prefix="bambuddy-label-")
    image_path = os.path.join(tmp_dir, "label.png")
    try:
        with open(image_path, "wb") as handle:
            handle.write(png_bytes)

        if not _PRINT_LOCK.acquire(blocking=False):
            raise PrinterBusy()
        try:
            argv = _print_argv(image_path)
            result = subprocess.run(
                argv,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=timeout,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(f"driver exited {result.returncode}")
        finally:
            _PRINT_LOCK.release()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# API handlers
# ---------------------------------------------------------------------------

@app.route("/health", methods=["GET"])
def health() -> "flask.Response":
    """Liveness probe for the service manager."""
    return jsonify({"status": "ok"})


@app.route("/print", methods=["POST"])
def print_label() -> tuple["flask.Response", int]:
    """Handle POST /print (authenticated, serializing, fails closed)."""
    expected_token = os.environ.get("LABEL_AGENT_TOKEN", "")
    provided_token = _bearer_token(request.headers.get("Authorization"))

    if not expected_token:
        return jsonify({"status": "error", "error": ERR_NOT_CONFIGURED}), 401
    if not _token_is_valid(provided_token, expected_token):
        return jsonify({"status": "error", "error": ERR_AUTH}), 401

    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"status": "error", "error": ERR_BAD_JSON}), 400

    try:
        kind, ident, name = _validate_payload(payload)
    except PayloadError as exc:
        return jsonify({"status": "error", "error": str(exc)}), 400

    try:
        png_bytes = render_label_png(kind, ident, name)
    except Exception:  # noqa: BLE001 - any render failure is a server error
        return jsonify({"status": "error", "error": ERR_RENDER}), 500

    try:
        _print_label(png_bytes)
    except PrinterBusy:
        return jsonify({"status": "error", "error": ERR_BUSY}), 409
    except subprocess.TimeoutExpired:
        return jsonify({"status": "error", "error": ERR_TIMEOUT}), 504
    except (OSError, RuntimeError):
        return jsonify({"status": "error", "error": ERR_PRINT}), 502

    # The subprocess exited 0 - and only now do we report success.
    return jsonify({"status": "ok", "kind": kind, "id": ident}), 200


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=9111)
