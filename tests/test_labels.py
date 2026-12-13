"""Unit tests for the bambuddy label agent.

Subprocess (niimprintx) calls are mocked so the tests never touch physical
hardware. They verify auth fail-closed behavior, payload validation, the exact
subprocess argv used to print, success/failure reporting, and that the rendered
image is a crisp 320x240 1-bit PNG.
"""

from __future__ import annotations

import errno
import os
import struct
import subprocess
import unittest
from unittest import mock

import label_agent as agent


# Locked spool QR geometry, recorded from the legacy spool layout before the
# right-column rework. The module scale and the QR bounding box (x0, y0, x1, y1)
# must never change, regardless of what fields are printed around the QR.
LOCKED_SPOOL_QR = {
    1: {"scale": 5, "bbox": (20, 13, 185, 178)},
    123: {"scale": 5, "bbox": (20, 13, 185, 178)},
    4567: {"scale": 5, "bbox": (20, 13, 185, 178)},
}


class _FakeCompletedProcess:
    """Stand-in for subprocess.CompletedProcess."""

    def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _png_dimensions(data: bytes) -> tuple[int, int, int, int]:
    """Return (width, height, bit_depth, color_type) from a PNG blob."""
    signature = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(signature):
        raise AssertionError("not a PNG")
    if data[12:16] != b"IHDR":
        raise AssertionError("missing IHDR")
    width = struct.unpack(">I", data[16:20])[0]
    height = struct.unpack(">I", data[20:24])[0]
    bit_depth = data[24]
    color_type = data[25]
    return width, height, bit_depth, color_type


class LabelAgentAuthTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "LABEL_AGENT_TOKEN": "secret-token",
            "NIIMPRINT_PATH": "/opt/niimprint/niimprint.py",
            "NIIMBOT_DEVICE": "/dev/ttyACM0",
            # Explicitly empty so the suite never inherits a LABEL_DRIVER from the
            # shell that runs it (e.g. LABEL_DRIVER=niimblue); this forces the
            # default legacy niimprintx driver for these tests.
            "LABEL_DRIVER": "",
        }
        self.env_patch = mock.patch.dict(os.environ, self.env)
        self.env_patch.start()
        self.client = agent.app.test_client()

    def tearDown(self):
        self.env_patch.stop()

    def _post(self, headers=None, json_body=None):
        return self.client.post(
            "/print",
            json=json_body,
            headers=headers or {},
        )

    def test_missing_auth_header_rejected(self):
        response = self._post(json_body={"kind": "spool", "id": 1, "name": "N"})
        self.assertEqual(response.status_code, 401)

    def test_wrong_token_rejected(self):
        response = self._post(
            headers={"Authorization": "Bearer wrong"},
            json_body={"kind": "spool", "id": 1, "name": "N"},
        )
        self.assertEqual(response.status_code, 401)

    def test_empty_bearer_rejected(self):
        response = self._post(
            headers={"Authorization": "Bearer "},
            json_body={"kind": "spool", "id": 1, "name": "N"},
        )
        self.assertEqual(response.status_code, 401)

    def test_non_bearer_scheme_rejected(self):
        response = self._post(
            headers={"Authorization": "Basic secret-token"},
            json_body={"kind": "spool", "id": 1, "name": "N"},
        )
        self.assertEqual(response.status_code, 401)

    def test_fails_closed_when_token_not_configured(self):
        with mock.patch.dict(os.environ, {"LABEL_AGENT_TOKEN": ""}):
            response = self._post(
                headers={"Authorization": "Bearer secret-token"},
                json_body={"kind": "spool", "id": 1, "name": "N"},
            )
        self.assertEqual(response.status_code, 401)


class LabelAgentPayloadTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "LABEL_AGENT_TOKEN": "secret-token",
            "NIIMPRINT_PATH": "/opt/niimprint/niimprint.py",
            "NIIMBOT_DEVICE": "/dev/ttyACM0",
            # Explicitly empty so the suite never inherits a LABEL_DRIVER from the
            # shell that runs it (e.g. LABEL_DRIVER=niimblue); this forces the
            # default legacy niimprintx driver for these tests.
            "LABEL_DRIVER": "",
        }
        self.env_patch = mock.patch.dict(os.environ, self.env)
        self.env_patch.start()
        self.client = agent.app.test_client()
        self.headers = {"Authorization": "Bearer secret-token"}

    def tearDown(self):
        self.env_patch.stop()

    def _post(self, json_body):
        return self.client.post("/print", json=json_body, headers=self.headers)

    def test_missing_body_rejected(self):
        response = self.client.post("/print", headers=self.headers)
        self.assertEqual(response.status_code, 400)

    def test_invalid_json_rejected(self):
        response = self.client.post(
            "/print",
            headers=self.headers,
            data="not json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_body_is_array_rejected(self):
        response = self._post(["spool", 1, "name"])
        self.assertEqual(response.status_code, 400)

    def test_invalid_kind_rejected(self):
        response = self._post({"kind": "roll", "id": 1, "name": "N"})
        self.assertEqual(response.status_code, 400)

    def test_missing_kind_rejected(self):
        response = self._post({"id": 1, "name": "N"})
        self.assertEqual(response.status_code, 400)

    def test_zero_id_rejected(self):
        response = self._post({"kind": "spool", "id": 0, "name": "N"})
        self.assertEqual(response.status_code, 400)

    def test_negative_id_rejected(self):
        response = self._post({"kind": "spool", "id": -5, "name": "N"})
        self.assertEqual(response.status_code, 400)

    def test_string_bad_id_rejected(self):
        response = self._post({"kind": "spool", "id": "abc", "name": "N"})
        self.assertEqual(response.status_code, 400)

    def test_float_id_rejected(self):
        response = self._post({"kind": "spool", "id": 1.5, "name": "N"})
        self.assertEqual(response.status_code, 400)

    def test_bool_id_rejected(self):
        response = self._post({"kind": "spool", "id": True, "name": "N"})
        self.assertEqual(response.status_code, 400)

    def test_missing_name_rejected(self):
        response = self._post({"kind": "spool", "id": 1})
        self.assertEqual(response.status_code, 400)

    def test_non_string_name_rejected(self):
        response = self._post({"kind": "spool", "id": 1, "name": 7})
        self.assertEqual(response.status_code, 400)

    def test_oversized_body_rejected(self):
        # Request body bounded to 8 KiB; an oversized body must be rejected
        # before it is ever parsed or printed.
        big_name = "A" * 9000
        response = self._post({"kind": "spool", "id": 1, "name": big_name})
        self.assertEqual(response.status_code, 413)

    def test_optional_fields_accepted_and_cleaned(self):
        # Optional brand/material/color are accepted, trimmed and passed through.
        result = agent._validate_payload({
            "kind": "spool", "id": 1, "name": "N",
            "brand": "  Bambu Lab  ", "material": "PLA", "color": "Jade White",
        })
        self.assertEqual(result, ("spool", 1, "N", "Bambu Lab", "PLA", "Jade White"))

    def test_optional_fields_absent_default_none(self):
        result = agent._validate_payload({"kind": "spool", "id": 1, "name": "N"})
        self.assertEqual(result, ("spool", 1, "N", None, None, None))

    def test_optional_fields_null_and_empty_default_none(self):
        result = agent._validate_payload({
            "kind": "spool", "id": 1, "name": "N",
            "brand": None, "material": "", "color": "   ",
        })
        self.assertEqual(result, ("spool", 1, "N", None, None, None))

    def test_optional_non_string_rejected(self):
        # A present non-string brand/material/color rejects with the field name.
        for field, value in [("brand", 7), ("material", ["x"]), ("color", 3.5)]:
            with self.assertRaises(agent.PayloadError) as ctx:
                agent._validate_payload({"kind": "spool", "id": 1, "name": "N", field: value})
            self.assertIn(field, str(ctx.exception))

    def test_optional_fields_control_chars_stripped_and_length_capped(self):
        result = agent._validate_payload({
            "kind": "spool", "id": 1, "name": "N",
            "brand": "A" * 80, "material": "PL\x00A", "color": "R\x01ed",
        })
        self.assertEqual(result[3], "A" * agent.MAX_LABEL_FIELD_CHARS)
        self.assertEqual(result[4], "PLA")
        self.assertEqual(result[5], "Red")

    def test_optional_non_string_field_returns_400(self):
        response = self._post({"kind": "spool", "id": 1, "name": "N", "brand": 7})
        self.assertEqual(response.status_code, 400)
        self.assertIn("brand", response.get_json()["error"])


class LabelAgentPrintTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "LABEL_AGENT_TOKEN": "secret-token",
            "NIIMPRINT_PATH": "/opt/niimprint/niimprint.py",
            "NIIMBOT_DEVICE": "/dev/ttyACM0",
            # Explicitly empty so the suite never inherits a LABEL_DRIVER from the
            # shell that runs it (e.g. LABEL_DRIVER=niimblue); this forces the
            # default legacy niimprintx driver for these tests.
            "LABEL_DRIVER": "",
        }
        self.env_patch = mock.patch.dict(os.environ, self.env)
        self.env_patch.start()
        self.client = agent.app.test_client()
        self.headers = {"Authorization": "Bearer secret-token"}

        self.mock_run = mock.patch.object(
            agent.subprocess, "run", autospec=True
        ).start()
        self.mock_run.return_value = _FakeCompletedProcess(0)

    def tearDown(self):
        mock.patch.stopall()
        self.env_patch.stop()

    def _post(self, json_body):
        return self.client.post("/print", json=json_body, headers=self.headers)

    def _image_path_from_argv(self, argv):
        """Extract the value following -i from a niimprint argv."""
        try:
            idx = argv.index("-i")
        except ValueError:
            self.fail("argv does not contain -i: %r" % (argv,))
        return argv[idx + 1]

    def test_success_reports_ok(self):
        with mock.patch("label_agent.subprocess.run", return_value=_FakeCompletedProcess(0)):
            response = self._post({"kind": "spool", "id": 12345, "name": "PLA WHITE"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "ok")

    def test_argv_is_fixed_and_correct(self):
        with mock.patch("label_agent.subprocess.run", return_value=_FakeCompletedProcess(0)) as run:
            self._post({"kind": "location", "id": 7, "name": "Location 7"})
        self.assertTrue(run.called)
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], os.sys.executable)
        self.assertEqual(argv[1], "/opt/niimprint/niimprint.py")
        self.assertEqual(argv[2:5], ["-m", "b1", "-c"])
        self.assertEqual(argv[5:7], ["usb", "-a"])
        self.assertEqual(argv[7], "/dev/ttyACM0")
        self.assertEqual(argv[8:10], ["-i", self._image_path_from_argv(argv)])
        self.assertEqual(argv[10:], ["-d", "5"])

    def test_honors_niimprint_python_interpreter(self):
        with mock.patch.dict(os.environ, {"NIIMPRINT_PYTHON": "/opt/venv/bin/python"}):
            with mock.patch("label_agent.subprocess.run", return_value=_FakeCompletedProcess(0)) as run:
                self._post({"kind": "spool", "id": 1, "name": "N"})
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "/opt/venv/bin/python")
        self.assertEqual(argv[1], "/opt/niimprint/niimprint.py")

    def test_default_driver_is_legacy_niimprintx(self):
        # With LABEL_DRIVER unset the agent must keep the legacy niimprintx
        # behavior: resolve to the default niimprintx driver and emit the exact
        # legacy argv, so existing installs are unaffected.
        with mock.patch.dict(os.environ, {"LABEL_DRIVER": ""}):
            self.assertEqual(agent._label_driver(), agent.DEFAULT_DRIVER)
            self.assertEqual(agent._label_driver(), "niimprintx")
            with mock.patch("label_agent.subprocess.run", return_value=_FakeCompletedProcess(0)) as run:
                self._post({"kind": "spool", "id": 1, "name": "N"})
            argv = run.call_args.args[0]
            self.assertEqual(argv[0], os.sys.executable)
            self.assertEqual(argv[1], "/opt/niimprint/niimprint.py")
            self.assertEqual(argv[2:5], ["-m", "b1", "-c"])
            self.assertEqual(argv[5:7], ["usb", "-a"])
            self.assertEqual(argv[7], "/dev/ttyACM0")
            self.assertEqual(argv[8:10], ["-i", self._image_path_from_argv(argv)])
            self.assertEqual(argv[10:], ["-d", "5"])

    def test_niimblue_driver_resolves_when_requested(self):
        with mock.patch.dict(os.environ, {"LABEL_DRIVER": "niimblue"}):
            self.assertEqual(agent._label_driver(), "niimblue")

    def test_niimblue_argv_uses_expected_args_and_dimensions(self):
        # The Niimblue CLI must be invoked with an argv list (no shell) and the
        # exact fixed arguments, including the 320x240 label dimensions.
        with mock.patch.dict(
            os.environ,
            {"LABEL_DRIVER": "niimblue", "NIIMBLUE_CLI": "/opt/niimblue/niimblue-cli"},
        ):
            with mock.patch("label_agent.subprocess.run", return_value=_FakeCompletedProcess(0)) as run:
                response = self._post({"kind": "spool", "id": 1, "name": "N"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(run.called)
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "/opt/niimblue/niimblue-cli")
        self.assertEqual(argv[1:14], [
            "print", "--transport", "serial", "--address",
            "/dev/ttyACM0", "--print-task", "B1",
            "--print-direction", "top", "--label-width",
            str(agent.IMAGE_WIDTH), "--label-height",
            str(agent.IMAGE_HEIGHT),
        ])
        # The last positional argument is the rendered PNG temp file.
        self.assertEqual(len(argv), 15)
        self.assertEqual(os.path.basename(argv[14]), "label.png")
        # Dimensions must be the fixed rendering resolution (320x240).
        self.assertEqual(argv[11], "320")
        self.assertEqual(argv[13], "240")

    def test_niimblue_requires_absolute_cli_path(self):
        with mock.patch.dict(
            os.environ,
            {"LABEL_DRIVER": "niimblue", "NIIMBLUE_CLI": "niimblue-cli"},
        ):
            with self.assertRaises(RuntimeError):
                agent._print_label(b"\x89PNG")

    def test_unsupported_driver_raises_fixed_config_error(self):
        # An unsupported LABEL_DRIVER must fail with the fixed configuration
        # error, never a raw value leaked to the client.
        with mock.patch.dict(os.environ, {"LABEL_DRIVER": "cups"}):
            with self.assertRaises(RuntimeError) as ctx:
                agent._print_label(b"\x89PNG")
        self.assertEqual(str(ctx.exception), agent.ERR_DRIVER)

    def test_unsupported_driver_reports_fixed_502(self):
        with mock.patch.dict(os.environ, {"LABEL_DRIVER": "cups"}):
            with mock.patch("label_agent.subprocess.run", return_value=_FakeCompletedProcess(0)):
                response = self._post({"kind": "spool", "id": 1, "name": "N"})
        self.assertEqual(response.status_code, 502)
        payload = response.get_json()
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], agent.ERR_PRINT)
        # The fixed message must not echo the unsupported value.
        self.assertNotIn("cups", payload["error"])

    def test_run_passed_timeout_and_devnull(self):
        with mock.patch("label_agent.subprocess.run", return_value=_FakeCompletedProcess(0)) as run:
            self._post({"kind": "spool", "id": 1, "name": "N"})
        kwargs = run.call_args.kwargs
        self.assertIsInstance(kwargs["timeout"], int)
        self.assertTrue(agent.MIN_PRINT_TIMEOUT_SECONDS <= kwargs["timeout"] <= agent.MAX_PRINT_TIMEOUT_SECONDS)
        # Raw driver output must not be echoed to the client; stdout is discarded
        # and only the stderr is captured (as a pipe) for the failure log.
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.PIPE)
        self.assertTrue(kwargs["text"])

    def test_printed_png_is_320x240_1bit(self):
        # The agent deletes its private temp dir after the run, so capture the
        # PNG bytes inside the mocked subprocess call, while the file still
        # exists.
        captured = {}

        def _fake_run(argv, **kwargs):
            path = self._image_path_from_argv(argv)
            with open(path, "rb") as handle:
                captured["data"] = handle.read()
            return _FakeCompletedProcess(0)

        with mock.patch("label_agent.subprocess.run", side_effect=_fake_run) as run:
            self._post({"kind": "spool", "id": 42, "name": "ABS BLACK"})
        self.assertTrue(run.called)
        width, height, bit_depth, color_type = _png_dimensions(captured["data"])
        self.assertEqual(width, 320)
        self.assertEqual(height, 240)
        self.assertEqual(bit_depth, 1)
        self.assertEqual(color_type, 0)

    def test_string_id_prints_successfully(self):
        with mock.patch("label_agent.subprocess.run", return_value=_FakeCompletedProcess(0)) as run:
            response = self._post({"kind": "spool", "id": "99", "name": "PETG"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(run.called)

    def test_nonzero_exit_reports_error(self):
        # The driver's raw stderr ('printer offline') must not leak into the API
        # response: the client gets a fixed, sanitized message.
        with mock.patch(
            "label_agent.subprocess.run",
            return_value=_FakeCompletedProcess(1, stdout="", stderr="printer offline"),
        ):
            response = self._post({"kind": "spool", "id": 1, "name": "N"})
        self.assertEqual(response.status_code, 502)
        payload = response.get_json()
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], agent.ERR_PRINT)
        self.assertNotIn("printer offline", payload["error"])

    def test_driver_failure_logs_stderr_tail_without_token(self):
        # On a driver non-zero exit the agent must emit one log record at ERROR
        # via the "label_agent" logger that carries the sanitized stderr tail,
        # and must never leak the bearer token into the log.
        with mock.patch(
            "label_agent.subprocess.run",
            return_value=_FakeCompletedProcess(
                1, stdout="", stderr="printer offline: usb 0xABC\x1b[31m\n"
            ),
        ):
            with self.assertLogs("label_agent", level="ERROR") as logs:
                response = self._post({"kind": "spool", "id": 1, "name": "N"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json()["error"], agent.ERR_PRINT)
        self.assertTrue(
            any("printer offline" in record for record in logs.output),
            "expected the driver stderr tail in the log records: %r" % (logs.output,),
        )
        # Control chars are stripped from the logged tail.
        self.assertTrue(any("\x1b" not in record for record in logs.output))
        for record in logs.output:
            self.assertNotIn("secret-token", record)

    def test_timeout_reports_error(self):
        with mock.patch(
            "label_agent.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["niimprint"], timeout=1),
        ):
            response = self._post({"kind": "spool", "id": 1, "name": "N"})
        self.assertEqual(response.status_code, 504)
        payload = response.get_json()
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], agent.ERR_TIMEOUT)

    def test_missing_cli_reports_error(self):
        with mock.patch(
            "label_agent.subprocess.run",
            side_effect=FileNotFoundError(errno.ENOENT, "no such file", "/opt/niimprint/niimprint.py"),
        ):
            response = self._post({"kind": "spool", "id": 1, "name": "N"})
        self.assertEqual(response.status_code, 502)
        payload = response.get_json()
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], agent.ERR_PRINT)

    def test_busy_returns_quickly(self):
        # Hold the print lock as if a long print is in flight, then confirm the
        # request returns 409 immediately and never invokes the driver.
        acquired = agent._PRINT_LOCK.acquire(blocking=False)
        self.assertTrue(acquired)
        try:
            with mock.patch(
                "label_agent.subprocess.run", return_value=_FakeCompletedProcess(0)
            ) as run:
                response = self._post({"kind": "spool", "id": 1, "name": "N"})
            self.assertEqual(response.status_code, 409)
            payload = response.get_json()
            self.assertEqual(payload["error"], agent.ERR_BUSY)
            self.assertEqual(run.call_count, 0)
        finally:
            agent._PRINT_LOCK.release()

    def test_timeout_clamped_to_bounds(self):
        with mock.patch.dict(os.environ, {"LABEL_AGENT_PRINT_TIMEOUT": "500"}):
            self.assertEqual(agent._print_timeout(), agent.MAX_PRINT_TIMEOUT_SECONDS)
        with mock.patch.dict(os.environ, {"LABEL_AGENT_PRINT_TIMEOUT": "0"}):
            self.assertEqual(agent._print_timeout(), agent.MIN_PRINT_TIMEOUT_SECONDS)
        with mock.patch.dict(os.environ, {"LABEL_AGENT_PRINT_TIMEOUT": "not-a-number"}):
            self.assertEqual(agent._print_timeout(), agent.DEFAULT_PRINT_TIMEOUT_SECONDS)

    def test_long_name_is_bounded(self):
        long_name = "A" * 500
        with mock.patch("label_agent.subprocess.run", return_value=_FakeCompletedProcess(0)):
            response = self._post({"kind": "spool", "id": 1, "name": long_name})
        self.assertEqual(response.status_code, 200)


class LabelAgentRenderTests(unittest.TestCase):
    def test_rendered_png_dimensions_and_color(self):
        data = agent.render_label_png("location", 12345, "PLA WHITE")
        width, height, bit_depth, color_type = _png_dimensions(data)
        self.assertEqual(width, 320)
        self.assertEqual(height, 240)
        self.assertEqual(bit_depth, 1)
        self.assertEqual(color_type, 0)

    def test_rendered_spool_png_dimensions_and_mode(self):
        from PIL import Image  # noqa: PLC0415
        import io  # noqa: PLC0415

        for ident in (7, 123, 4567, 123456):
            data = agent.render_label_png("spool", ident, "PLA WHITE")
            img = Image.open(io.BytesIO(data))
            self.assertEqual(img.mode, "1")
            self.assertEqual(img.size, (320, 240))
            self.assertEqual(img.getpixel((0, 0)), 255)  # white background

    def test_rendered_png_has_white_quiet_zone(self):
        data = agent.render_label_png("location", 9, "Shelf 9")
        width, height, _, _ = _png_dimensions(data)
        # Parse decompressed pixels to confirm the outer edge is white (1) so the
        # quiet zone really exists.
        from PIL import Image  # noqa: PLC0415
        import io  # noqa: PLC0415

        img = Image.open(io.BytesIO(data))
        self.assertEqual(img.mode, "1")
        self.assertEqual(img.size, (width, height))
        # In PIL mode '1' white is reported as 255; the built-in quiet zone must
        # produce white at the image corners.
        self.assertEqual(img.getpixel((0, 0)), 255)
        self.assertEqual(img.getpixel((width - 1, 0)), 255)
        self.assertEqual(img.getpixel((0, height - 1)), 255)
        self.assertEqual(img.getpixel((width - 1, height - 1)), 255)

    def test_temperature_exception_propagates_for_bad_config(self):
        # A missing NIIMPRINT_PATH must be reported as a failure, never success.
        # LABEL_DRIVER is pinned empty so this exercises the legacy niimprintx
        # config check even when the shell that runs the suite set it to niimblue.
        with mock.patch.dict(
            os.environ,
            {"NIIMPRINT_PATH": "", "NIIMBOT_DEVICE": "/dev/ttyACM0", "LABEL_DRIVER": ""},
            clear=False,
        ):
            with self.assertRaises(RuntimeError):
                agent._print_label(b"\x89PNG")


class _LabelImage:
    """Decode a rendered label into a mode-1 PIL image plus helpers."""

    def __init__(self, data: bytes):
        from PIL import Image  # noqa: PLC0415
        import io  # noqa: PLC0415

        self.image = Image.open(io.BytesIO(data))
        self.pixels = self.image.load()

    def dark(self, x: int, y: int) -> bool:
        return self.pixels[x, y] == 0

    def dark_count_in_row(self, y: int, x0: int = 0, x1: int = agent.IMAGE_WIDTH) -> int:
        return sum(1 for x in range(x0, x1) if self.dark(x, y))

    def dark_count_in_col(self, x: int, y0: int, y1: int) -> int:
        return sum(1 for y in range(y0, y1) if self.dark(x, y))


class SpoolLabelLayoutTests(unittest.TestCase):
    """Geometry of the spool layout: left QR, right column, black band."""

    def _render(self, ident: int, name: str = "Bambu PLA Basic Black", brand=None, material=None, color=None) -> _LabelImage:
        return _LabelImage(agent.render_label_png("spool", ident, name, brand, material, color))

    def _layout(self, ident: int, brand: str = "", material: str = "", color: str = "") -> dict:
        matrix = agent._qr_matrix(f"bambuddy-kiosk:spool:{ident}")
        return agent.layout_spool(len(matrix), ident, brand, material, color)

    def test_qr_left_with_exactly_four_module_quiet_zone(self):
        # The leftmost QR module column must sit exactly QUIET_ZONE_MODULES
        # module widths from the image edge: the pixels before it are white.
        for ident in (7, 123, 4567):
            layout = self._layout(ident)
            scale = layout["qr_scale"]
            self.assertEqual(layout["qr_left"], agent.QUIET_ZONE_MODULES * scale)
            img = self._render(ident)
            quiet_width = agent.QUIET_ZONE_MODULES * scale
            for x in range(quiet_width):
                self.assertEqual(
                    img.dark_count_in_col(x, 0, layout["band_top"]),
                    0,
                    f"column {x} above the band must be quiet (white)",
                )
            # The first QR payload column sits a further 4 modules in (the
            # matrix carries its own border), so ink starts there.
            first_module = quiet_width + agent.QUIET_ZONE_MODULES * scale
            self.assertGreater(img.dark_count_in_col(first_module, 0, 196), 0)

    def test_spool_qr_decodes_when_opencv_available(self):
        """Decode the rendered QR (when cv2 is importable) and check placement."""
        try:
            import cv2  # noqa: PLC0415
        except ImportError:
            self.skipTest("cv2 not available")
        import numpy  # noqa: PLC0415

        for ident in (7, 123, 4567):
            data = agent.render_label_png("spool", ident, "Bambu PLA Basic Black")
            arr = numpy.asarray(_LabelImage(data).image.convert("L"))
            detector = cv2.QRCodeDetector()
            ok, decoded, points, _ = detector.detectAndDecodeMulti(arr)
            self.assertTrue(ok)
            self.assertIn(f"bambuddy-kiosk:spool:{ident}", list(decoded))
            # The detected QR corner must be in the left half of the label.
            corner_x = min(float(pt[0]) for pt in points[0])
            self.assertLess(corner_x, agent.IMAGE_WIDTH / 2)

    def test_bottom_band_is_solid_black_full_width(self):
        for ident in (7, 123, 4567):
            layout = self._layout(ident)
            img = self._render(ident)
            band_top = layout["band_top"]
            self.assertEqual(band_top, agent.IMAGE_HEIGHT - agent.SPOOL_TEXT_BAND_HEIGHT)
            # The band's first and last rows are solid black across the width
            # (they carry no glyphs).
            for y in (band_top, agent.IMAGE_HEIGHT - 1):
                self.assertEqual(img.dark_count_in_row(y), agent.IMAGE_WIDTH)
            # Rows above the band are mostly white (QR + circle ink only).
            for y in (10, 60, 100, band_top - 1):
                self.assertLess(img.dark_count_in_row(y), agent.IMAGE_WIDTH / 2)

    def test_circle_and_qr_do_not_overlap(self):
        for ident in (1, 7, 42, 123, 4567, 123456, 2147483647):
            layout = self._layout(ident)
            qr_right = layout["qr_left"] + layout["qr_pixels"]
            img = self._render(ident, "N")
            # Right of the QR block: the circle ink; left of it: only the QR.
            # The gap columns between them must be blank white.
            gap_l = qr_right
            gap_r = layout["center_x"] - layout["radius_limit"]
            for x in range(gap_l, max(gap_l, gap_r - 1)):
                self.assertEqual(
                    img.dark_count_in_col(x, 0, layout["band_top"]),
                    0,
                    f"gap column {x} must be white (ident {ident})",
                )
            # Circle ink exists right of the gap and stays inside its bounds.
            ring = [
                (x, y)
                for y in range(layout["band_top"])
                for x in range(gap_r - 1, agent.IMAGE_WIDTH)
                if img.dark(x, y)
            ]
            self.assertTrue(ring)
            for x, y in ring:
                self.assertGreaterEqual(x, layout["center_x"] - layout["radius_limit"] - 1)
                self.assertLessEqual(x, layout["center_x"] + layout["radius_limit"] + 1)
                self.assertGreaterEqual(y, layout["center_y"] - layout["radius_limit"] - 1)
                self.assertLessEqual(y, layout["center_y"] + layout["radius_limit"] + 1)

    def test_number_stays_inside_circle_bounds(self):
        # 4- and 6-digit ids: the digit ink must sit strictly inside the ring
        # (radius <= ring inner edge) and be centered in the circle.
        import math  # noqa: PLC0415

        for ident in (4567, 123456, 2147483647):
            layout = self._layout(ident)
            img = self._render(ident, "N")
            cx, cy = layout["center_x"], layout["center_y"]
            ring_center = layout["radius_limit"] - agent.SPOOL_CIRCLE_STROKE_WIDTH // 2
            inner = ring_center - agent.SPOOL_CIRCLE_STROKE_WIDTH
            max_ink = 0.0
            ink_points = 0
            for y in range(layout["band_top"]):
                for x in range(cx - ring_center, cx + ring_center + 1):
                    if not img.dark(x, y):
                        continue
                    dist = math.hypot(x - cx, y - cy)
                    if dist <= inner - 1:
                        max_ink = max(max_ink, dist)
                        ink_points += 1
            self.assertGreater(ink_points, 50, "digit ink must exist inside the ring")
            self.assertLessEqual(max_ink, inner - agent.SPOOL_CIRCLE_TEXT_PAD + 1)

    def test_layout_helper_exposes_testable_geometry(self):
        layout = self._layout(123)
        self.assertEqual(layout["qr_left"], agent.QUIET_ZONE_MODULES * layout["qr_scale"])
        self.assertEqual(layout["band_top"], 196)
        self.assertEqual(layout["band_height"], agent.SPOOL_TEXT_BAND_HEIGHT)
        # No brand/material passed: the brand band and material box are omitted.
        self.assertIsNone(layout["brand_band"])
        self.assertIsNone(layout["material_box"])
        # Circle centered in the right column, not the legacy full-width center.
        self.assertEqual(
            layout["center_x"],
            (layout["right_x0"] + layout["right_x1"]) // 2,
        )
        # Circle centre sits at the QR's vertical centre.
        self.assertEqual(layout["center_y"], layout["qr_center_y"])
        self.assertGreaterEqual(layout["radius_limit"], 8)
        # Circle never crosses the band or the right edge.
        self.assertLessEqual(
            layout["center_y"] + layout["radius_limit"], layout["band_top"] - 1
        )
        self.assertLessEqual(
            layout["center_x"] + layout["radius_limit"],
            agent.IMAGE_WIDTH - agent.SPOOL_CIRCLE_RIGHT_MARGIN,
        )

    def test_long_name_is_truncated_to_band_width(self):
        from PIL import ImageFont  # noqa: PLC0415

        font = agent._bold_font(agent.SPOOL_NAME_FONT_SIZE)
        max_w = agent.IMAGE_WIDTH - 2 * agent.SPOOL_BAND_TEXT_INSET
        fitted = agent._truncate_to_fit(font, "Bambu PLA Basic Black", max_w)
        self.assertLessEqual(font.getlength(fitted), max_w)
        # The full name does not fit at the bold size, so it must be truncated.
        self.assertNotEqual(fitted, "Bambu PLA Basic Black")
        self.assertTrue(fitted.endswith("..."))

    def test_band_name_fits_even_for_max_length_names(self):
        img = self._render(1, "A" * 60)
        layout = self._layout(1)
        max_w = agent.IMAGE_WIDTH - 2 * agent.SPOOL_BAND_TEXT_INSET
        # No white (text) pixel may appear in the side padding columns.
        for y in range(layout["band_top"], agent.IMAGE_HEIGHT):
            for x in list(range(0, 2)) + list(range(agent.IMAGE_WIDTH - 2, agent.IMAGE_WIDTH)):
                self.assertTrue(img.dark(x, y), f"band margin pixel ({x},{y}) must stay black")

    # ------------------------------------------------------------------ #
    # New right-column layout: locked QR, brand band, circle, material.  #
    # ------------------------------------------------------------------ #

    def _rect_overlap(self, a, b) -> bool:
        """Whether two exclusive (x0,y0,x1,y1) rectangles intersect."""
        return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])

    def _crop_region(self, data: bytes, rect):
        from PIL import Image  # noqa: PLC0415
        import io  # noqa: PLC0415

        img = Image.open(io.BytesIO(data))
        x0, y0, x1, y1 = rect
        return img.crop((x0, y0, x1, y1))

    def test_qr_scale_and_bbox_locked(self):
        # The QR module scale and bounding box are recorded constants and must
        # never change even though the surrounding layout is reworked.
        for ident, expected in LOCKED_SPOOL_QR.items():
            layout = self._layout(ident)
            self.assertEqual(layout["qr_scale"], expected["scale"], f"id {ident}")
            self.assertEqual(layout["qr_bbox"], expected["bbox"], f"id {ident}")
            # The QR region is identical across ids (same content length).
            self.assertEqual(layout["qr_top"], 13, f"id {ident}")
            self.assertEqual(layout["qr_left"], agent.QUIET_ZONE_MODULES * layout["qr_scale"], f"id {ident}")

    def test_qr_is_rendered_at_locked_position(self):
        # The rendered QR must occupy exactly the recorded bounding box: the
        # pixels just outside it (left/top) stay white, and the region that the
        # locked bbox spans carries the finder-pattern ink. The quiet-zone checks
        # are scoped to the QR's own columns/rows so the brand band (which sits to
        # the right and above) does not affect them.
        for ident, expected in LOCKED_SPOOL_QR.items():
            layout = self._layout(ident)
            img = self._render(ident, "Bambu PLA Basic Black", "Bambu Lab", "PLA", "Black")
            x0, y0, x1, y1 = expected["bbox"]
            # Left quiet zone: columns before the QR are white for its full height.
            for x in range(x0):
                self.assertEqual(img.dark_count_in_col(x, y0, y1), 0, f"id {ident} left quiet col {x}")
            # Top quiet zone: rows before the QR are white across its columns.
            for y in range(y0):
                self.assertEqual(img.dark_count_in_row(y, x0, x1), 0, f"id {ident} top quiet row {y}")
            # The finder pattern (top-left of the matrix, past the matrix's own
            # border) is inked at exactly the locked position.
            finder_col = x0 + agent.QUIET_ZONE_MODULES * layout["qr_scale"]
            self.assertGreater(
                img.dark_count_in_col(finder_col, y0, y1),
                0,
                f"id {ident} finder-pattern ink at column {finder_col}",
            )

    def test_brand_band_is_truncated_to_five_chars(self):
        # Brand is reduced to its first five characters before drawing.
        with_brand_8 = self._crop_region(
            agent.render_label_png("spool", 1, "N", "ABCDEFGH", "PLA", "Black"),
            self._layout(1, "ABCDEFGH", "PLA", "Black")["brand_band"],
        )
        with_brand_5 = self._crop_region(
            agent.render_label_png("spool", 1, "N", "ABCDE", "PLA", "Black"),
            self._layout(1, "ABCDE", "PLA", "Black")["brand_band"],
        )
        self.assertEqual(with_brand_8.tobytes(), with_brand_5.tobytes())
        # A shorter brand renders differently, proving the first five are used.
        with_brand_3 = self._crop_region(
            agent.render_label_png("spool", 1, "N", "ABC", "PLA", "Black"),
            self._layout(1, "ABC", "PLA", "Black")["brand_band"],
        )
        self.assertNotEqual(with_brand_8.tobytes(), with_brand_3.tobytes())

    def test_brand_band_black_across_right_column_with_white_text(self):
        layout = self._layout(1, "Bambu Lab", "PLA", "Black")
        band = layout["brand_band"]
        self.assertIsNotNone(band)
        x0, y0, x1, y1 = band
        # The band spans the full right-column width.
        self.assertEqual(x0, layout["right_x0"])
        self.assertEqual(x1, layout["right_x1"])
        img = self._render(1, "N", "Bambu Lab", "PLA", "Black")
        # The top padding row is solid black across the full right column.
        self.assertEqual(
            img.dark_count_in_row(y0, x0, x1),
            x1 - x0,
            "brand band top row must be solid black across the right column",
        )
        # White text pixels exist inside the band (the brand text).
        white = any(
            not img.dark(x, y)
            for y in range(y0, y1)
            for x in range(x0, x1)
        )
        self.assertTrue(white, "brand band must contain white text pixels")

    def test_circle_center_y_equals_qr_center_y(self):
        for ident in (1, 123, 4567):
            layout = self._layout(ident, "Bambu Lab", "PLA", "Black")
            self.assertLessEqual(abs(layout["center_y"] - layout["qr_center_y"]), 1, f"id {ident}")
            self.assertEqual(layout["center_x"], (layout["right_x0"] + layout["right_x1"]) // 2, f"id {ident}")

    def test_no_overlap_among_qr_brand_circle_material_band(self):
        for ident in (1, 123, 4567):
            layout = self._layout(ident, "Bambu Lab", "PETG", "Black")
            circle = (
                layout["center_x"] - layout["radius_limit"],
                layout["center_y"] - layout["radius_limit"],
                layout["center_x"] + layout["radius_limit"],
                layout["center_y"] + layout["radius_limit"],
            )
            rects = {
                "qr": layout["qr_bbox"],
                "brand": layout["brand_band"],
                "circle": circle,
                "material": layout["material_box"],
                "band": layout["bottom_band"],
            }
            names = list(rects)
            for i in range(len(names)):
                for j in range(i + 1, len(names)):
                    a, b = rects[names[i]], rects[names[j]]
                    self.assertIsNotNone(a, names[i])
                    self.assertIsNotNone(b, names[j])
                    self.assertFalse(
                        self._rect_overlap(a, b),
                        f"id {ident}: {names[i]} {a} overlaps {names[j]} {b}",
                    )
            # Everything stays inside the label canvas.
            for name, r in rects.items():
                self.assertGreaterEqual(r[0], 0, f"id {ident} {name}")
                self.assertGreaterEqual(r[1], 0, f"id {ident} {name}")
                self.assertLessEqual(r[2], agent.IMAGE_WIDTH, f"id {ident} {name}")
                self.assertLessEqual(r[3], agent.IMAGE_HEIGHT, f"id {ident} {name}")

    def test_circle_radius_is_fixed_and_smaller_than_legacy(self):
        # The circle radius is pinned to a value smaller than the legacy 57 px
        # (the legacy circle was as large as the geometry allowed).
        for ident in (1, 123, 4567):
            layout = self._layout(ident, "Bambu Lab", "PLA", "Black")
            self.assertEqual(layout["radius_limit"], agent.SPOOL_CIRCLE_RADIUS)
            self.assertLess(layout["radius_limit"], 57, f"id {ident}")
            self.assertEqual(layout["center_x"], layout["right_cx"], f"id {ident}")
            self.assertLessEqual(
                abs(layout["center_y"] - layout["qr_center_y"]), 1, f"id {ident}"
            )

    def test_right_column_is_grouped_around_the_circle(self):
        # The brand band and material text are grouped around the fixed circle,
        # not pinned to the top/right edges: band bottom sits exactly the column
        # gap above the circle top and the material text exactly the gap below
        # the circle bottom, ending at least 3 px above the bottom band.
        for ident in (1, 123, 4567):
            layout = self._layout(ident, "Bambu Lab", "PLA", "Black")
            circle_top = layout["center_y"] - layout["radius_limit"]
            circle_bottom = layout["center_y"] + layout["radius_limit"]
            self.assertIsNotNone(layout["brand_band"], f"id {ident}")
            self.assertEqual(
                layout["brand_band"][3],
                circle_top - agent.SPOOL_RIGHT_COLUMN_GAP,
                f"id {ident} brand band bottom",
            )
            self.assertGreaterEqual(layout["brand_band"][1], 0, f"id {ident} brand band top")
            self.assertIsNotNone(layout["material_box"], f"id {ident}")
            self.assertEqual(
                layout["material_box"][1],
                circle_bottom + agent.SPOOL_RIGHT_COLUMN_GAP,
                f"id {ident} material top",
            )
            self.assertLessEqual(
                layout["material_box"][3],
                layout["band_top"] - agent.SPOOL_LAYOUT_GAP,
                f"id {ident} material must end above the band",
            )

    def test_spool_number_font_shrinks_only_for_four_plus_digits(self):
        from PIL import Image, ImageDraw  # noqa: PLC0415

        draw = ImageDraw.Draw(Image.new("1", (320, 240), 1))
        radius = agent.SPOOL_CIRCLE_RADIUS
        three = agent._spool_number_font_size(draw, "123", radius)
        four = agent._spool_number_font_size(draw, "4567", radius)
        # A 3-digit id keeps the base size (no shrink); 4+ digits shrink below it.
        self.assertEqual(three, agent.SPOOL_NUMBER_FONT_SIZE)
        self.assertLess(four, three)
        # The widest allowed id must still fit the ring (never overflow).
        max_id = agent._spool_number_font_size(draw, "2147483647", radius)
        self.assertGreaterEqual(max_id, agent.SPOOL_NUMBER_MIN_FONT_SIZE)

    def test_brand_and_material_omitted_cleanly_when_missing(self):
        layout = self._layout(1)
        self.assertIsNone(layout["brand_band"])
        self.assertIsNone(layout["material_box"])
        # No brand band or material text ink in the right column above the band.
        img = self._render(1, "N")
        for y in range(0, 160):
            if layout["band_top"] <= y:
                continue
            # Above the band, only the QR (x < 193) and the circle ink remain.
            right_ink = img.dark_count_in_row(10, 193, 320)
            self.assertEqual(right_ink, 0, "no brand band ink when no brand")
            self.assertEqual(
                img.dark_count_in_row(165, 193, 320),
                0,
                "no material text ink when no material",
            )
        # With a brand but no material, the band exists but the material box does not.
        layout_b = self._layout(1, "Bambu Lab")
        self.assertIsNotNone(layout_b["brand_band"])
        self.assertIsNone(layout_b["material_box"])
        # With a material but no brand, the band is omitted but the material exists.
        layout_m = self._layout(1, "", "PLA")
        self.assertIsNone(layout_m["brand_band"])
        self.assertIsNotNone(layout_m["material_box"])

    def test_bottom_band_shows_color_not_name(self):
        # Two colours produce different band pixels but an identical QR region.
        a = agent.render_label_png("spool", 1, "Some Spool Name", "Bambu Lab", "PLA", "Red")
        b = agent.render_label_png("spool", 1, "Some Spool Name", "Bambu Lab", "PLA", "Blue")
        layout = self._layout(1, "Bambu Lab", "PLA", "Red")
        qr = layout["qr_bbox"]
        band = layout["bottom_band"]
        qr_a = self._crop_region(a, qr).tobytes()
        qr_b = self._crop_region(b, qr).tobytes()
        self.assertEqual(qr_a, qr_b, "QR region must be identical across colours")
        band_a = self._crop_region(a, band).tobytes()
        band_b = self._crop_region(b, band).tobytes()
        self.assertNotEqual(band_a, band_b, "different colours must change the band pixels")
        # The band uses the supplied colour, not the fallback name.
        fallback = agent.render_label_png("spool", 1, "Some Spool Name", "Bambu Lab", "PLA", None)
        name_only = agent.render_label_png("spool", 1, "Red", "Bambu Lab", "PLA", None)
        band_fallback = self._crop_region(fallback, band).tobytes()
        band_name_red = self._crop_region(name_only, band).tobytes()
        # The colour "Red" band must not equal the fallback name band (name is
        # "Some Spool Name"), and it must be identical to drawing the name "Red".
        band_red = self._crop_region(a, band).tobytes()
        self.assertNotEqual(band_red, band_fallback)
        self.assertEqual(band_red, band_name_red)


class LocationLabelHashTests(unittest.TestCase):
    """Location labels must stay byte-identical to the legacy layout."""

    # Recorded hashes from the legacy location renderer.
    LOCATION_HASHES = {
        (9, "Shelf 9"): "d52af2a4331631d83ed3d587dd4fa542167b02684305719228395bb7920e5fa3",
        (12, "Bin 3"): "3ee06280a4104abcaf60481166712b576743c784613cce810a657fec8e5d8de3",
    }

    def test_location_labels_byte_identical(self):
        import hashlib  # noqa: PLC0415

        for (ident, name), expected in self.LOCATION_HASHES.items():
            data = agent.render_label_png("location", ident, name)
            self.assertEqual(hashlib.sha256(data).hexdigest(), expected, f"location {ident} {name!r}")


if __name__ == "__main__":
    unittest.main()
