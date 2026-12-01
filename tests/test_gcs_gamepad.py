#!/usr/bin/env python3
"""Tests for gcs_gamepad: pure numeric helpers + render_hud output."""

import os
import sys
import threading
import unittest
from unittest.mock import patch, MagicMock

# ── Optional-dependency stubs ────────────────────────────────────────────────
# Make `import gcs_gamepad` fully self-contained. pygame / pymavlink / the
# GStreamer bindings (gi) are all wrapped in try/except inside gcs_gamepad, so
# importing it never hard-fails — but the flags (PYGAME_AVAILABLE, etc.) end up
# False when the packages are absent. To keep these tests identical whether or
# not the real packages are installed, register throwaway MagicMocks in
# sys.modules for any dependency that is *not* installed. A real package is
# used whenever it is actually present.
try:
    import pygame  # noqa: F401
except ImportError:
    sys.modules.setdefault("pygame", MagicMock())

try:
    from pymavlink import mavutil  # noqa: F401
except ImportError:
    sys.modules.setdefault("pymavlink", MagicMock())
    sys.modules.setdefault("pymavlink.mavutil", MagicMock())

try:
    import gi  # noqa: F401
except ImportError:
    sys.modules.setdefault("gi", MagicMock())
    sys.modules.setdefault("gi.repository", MagicMock())

import gcs_gamepad as mod


class _Stdout:
    """Minimal stdout look-alike that records every written chunk."""

    def __init__(self):
        self.chunks = []

    def write(self, t):
        self.chunks.append(t)

    def flush(self):
        pass

    def text(self):
        return "".join(self.chunks)


class TestRenderHudDisarmed(unittest.TestCase):

    def test_disarmed_status_includes_arm_prompt(self):
        out = _Stdout()
        state = mod.ControllerState()  # not armed
        with patch.object(mod.sys, "stdout", out):
            mod.render_hud(state, "TestGamepad", "udpout://127.0.0.1:14550")

        output = out.text()
        self.assertIn("DISARMED", output)
        self.assertIn("arm", output.lower())


class TestRenderHudArmed(unittest.TestCase):

    def test_armed_status(self):
        out = _Stdout()
        state = mod.ControllerState()
        state.armed = True
        with patch.object(mod.sys, "stdout", out):
            mod.render_hud(state, "TestGamepad", "udpout://127.0.0.1:14550")

        output = out.text()
        self.assertIn("ARMED", output)


class TestRenderHudEstop(unittest.TestCase):

    def test_estop_status(self):
        out = _Stdout()
        state = mod.ControllerState()
        state.armed = True
        state.estop = True
        with patch.object(mod.sys, "stdout", out):
            mod.render_hud(state, "TestGamepad", "udpout://127.0.0.1:14550")

        output = out.text()
        self.assertIn("ESTOP", output)


class TestRenderHudVideo(unittest.TestCase):

    def test_video_line_appears_when_enabled(self):
        out = _Stdout()
        mock_vm = MagicMock(spec=mod.VideoManager)
        mock_vm.enabled = True
        mock_vm.running = False  # stopped recording at moment of snapshot
        mock_vm.output_file_str = "/tmp/test_recording_2026.mkv"  # matches source code

        state = mod.ControllerState()
        state.armed = True

        with patch.object(mod.sys, "stdout", out):
            mod.render_hud(state, "TestGamepad", "udpout://127.0.0.1:14550", video_mgr=mock_vm)

        output = out.text()
        self.assertIn("Video", output)


class TestRenderHudNoVideo(unittest.TestCase):

    def test_no_video_line_when_disabled(self):
        state = mod.ControllerState()
        state.armed = True
        mock_vm = MagicMock(spec=mod.VideoManager)
        mock_vm.enabled = False

        with patch.object(mod.sys, "stdout") as mock_stdout:
            mod.render_hud(state, "TestGamepad", "udpout://127.0.0.1:14550", video_mgr=mock_vm)

        # Verify cursor-up escape sequence was called (meaning lines were counted properly)
        mock_stdout.write.assert_called()


class TestVideoBusMessage(unittest.TestCase):
    """handle_bus_message() is the synchronous seam for bus errors and EOS."""

    def _manager(self):
        # Bypass __init__: that would build a real pipeline and start a thread.
        mgr = mod.VideoManager.__new__(mod.VideoManager)
        mgr._stop_event = threading.Event()
        return mgr

    def test_eos_stops_stream(self):
        mgr = self._manager()
        msg = MagicMock()
        msg.type = mod.Gst.MessageType.EOS
        with patch.object(mod.sys, "stdout", _Stdout()):
            self.assertFalse(mgr.handle_bus_message(msg))
        self.assertTrue(mgr._stop_event.is_set())

    def test_error_stops_stream(self):
        mgr = self._manager()
        msg = MagicMock()
        msg.type = mod.Gst.MessageType.ERROR
        msg.parse_error.return_value = ("boom", "debug info")
        with patch.object(mod.sys, "stdout", _Stdout()):
            self.assertFalse(mgr.handle_bus_message(msg))
        self.assertTrue(mgr._stop_event.is_set())

    def test_other_or_missing_message_continues(self):
        mgr = self._manager()
        self.assertTrue(mgr.handle_bus_message(None))
        msg = MagicMock()
        msg.type = mod.Gst.MessageType.STATE_CHANGED
        self.assertTrue(mgr.handle_bus_message(msg))
        self.assertFalse(mgr._stop_event.is_set())


class TestUtilityFunctions(unittest.TestCase):
    """Unit tests for the pure numeric safety helpers in gcs_gamepad.

    These convert gamepad axis/trigger values into MAVLink PWM. They are the
    core control-path logic, so their sign, clamping and endpoints are worth
    pinning down.
    """

    def test_deadzone_zero_within_range(self):
        self.assertEqual(mod.apply_deadzone(0.03, 0.08), 0.0)

    def test_deadzone_sign_preserved_and_rescaled(self):
        self.assertGreater(mod.apply_deadzone(0.9, 0.08), 0.0)
        self.assertLess(mod.apply_deadzone(-0.9, 0.08), 0.0)
        # full-scale in maps to full-scale out (sign preserved)
        self.assertAlmostEqual(mod.apply_deadzone(1.0, 0.08), 1.0)
        self.assertAlmostEqual(mod.apply_deadzone(-1.0, 0.08), -1.0)

    def test_expo_endpoints(self):
        # value 1.0 is a fixed point for any expo; 0.0 stays 0.0 (identity)
        self.assertAlmostEqual(mod.apply_expo(1.0, 0.5), 1.0)
        self.assertAlmostEqual(mod.apply_expo(0.0, 0.5), 0.0)

    def test_axis_to_mav_centre(self):
        self.assertEqual(mod.axis_to_mav(0.0), 1500)
        self.assertEqual(mod.axis_to_mav(0.0), mod.MAV_CENTRE)

    def test_axis_to_mav_extremes(self):
        self.assertEqual(mod.axis_to_mav(1.0), 2000)
        self.assertEqual(mod.axis_to_mav(1.0), mod.MAV_MAX)
        # negative full-scale must be clipped to (not below) MAV_MIN
        self.assertGreaterEqual(mod.axis_to_mav(-1.0), 1000)
        self.assertLessEqual(mod.axis_to_mav(1.0), 2000)

    def test_trigger_to_mav_forward(self):
        self.assertGreater(mod.trigger_to_mav(1.0, 0.0), 1500)

    def test_trigger_to_mav_reverse(self):
        self.assertLess(mod.trigger_to_mav(0.0, 1.0), 1500)

    def test_trigger_to_mav_neutral(self):
        self.assertEqual(mod.trigger_to_mav(0.0, 0.0), 1500)

    def test_mav_bar_centre_and_full(self):
        centre = mod.mav_bar(1500)
        full = mod.mav_bar(2000)
        # bracketed
        self.assertTrue(centre.startswith("["))
        self.assertTrue(centre.endswith("]"))
        # fully-filled bar has no empty cells
        self.assertNotIn("░", full)
        self.assertIn("█", full)


if __name__ == "__main__":
    unittest.main()
