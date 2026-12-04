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
        # Raw driver output must not be captured or echoed to the client.
        self.assertIs(kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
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
        data = agent.render_label_png("spool", 12345, "PLA WHITE")
        width, height, bit_depth, color_type = _png_dimensions(data)
        self.assertEqual(width, 320)
        self.assertEqual(height, 240)
        self.assertEqual(bit_depth, 1)
        self.assertEqual(color_type, 0)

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


if __name__ == "__main__":
    unittest.main()
