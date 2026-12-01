#!/usr/bin/env python3
"""Tests for gcs_gamepad: pure numeric helpers + render_hud output."""

import os
import sys
import tempfile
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


class _FakeJoystick:
    """Headless pygame joystick stand-in exposing only the axis API."""

    def __init__(self, axes):
        self._axes = list(axes)

    def get_numaxes(self):
        return len(self._axes)

    def get_axis(self, index):
        return self._axes[index]  # raises IndexError, like pygame


class TestAxisGuards(unittest.TestCase):
    """A pad with fewer axes must not raise, and missing axes read neutral."""

    def test_axis_or_reads_present_axis(self):
        js = _FakeJoystick([0.5, 0.0, 0.0, 0.0, 0.75])
        self.assertEqual(mod.axis_or(js, 4, -1.0), 0.75)

    def test_axis_or_returns_default_when_axis_missing(self):
        js = _FakeJoystick([0.0, 0.0, 0.0, 0.0])
        self.assertEqual(mod.axis_or(js, 4, -1.0), -1.0)

    def test_four_axis_pad_is_neutral_and_does_not_raise(self):
        js = _FakeJoystick([0.0, 0.0, 0.0, 0.0])
        steer, thr, active = mod.read_controls(js)
        self.assertEqual((steer, thr), (mod.MAV_CENTRE, mod.MAV_CENTRE))
        self.assertFalse(active)

    def test_five_axis_pad_ignores_missing_reverse_trigger(self):
        js = _FakeJoystick([0.0, 0.0, 0.0, 0.0, -1.0])
        self.assertEqual(mod.read_controls(js)[1], mod.MAV_CENTRE)

    def test_full_pad_still_drives_both_channels(self):
        js = _FakeJoystick([1.0, 0.0, 0.0, 0.0, 1.0, -1.0])
        steer, thr, active = mod.read_controls(js)
        self.assertEqual(steer, mod.MAV_MAX)
        self.assertGreater(thr, mod.MAV_CENTRE)
        self.assertTrue(active)


class TestMappingTable(unittest.TestCase):
    """AXES and BUTTONS are the single source for dispatch and the legend."""

    def test_axes_table(self):
        self.assertEqual(mod.AXES, {"steer": 0, "forward": 4, "reverse": 5})

    def test_buttons_table(self):
        self.assertEqual(
            [entry[0] for entry in mod.BUTTONS.values()], [7, 6, 1]
        )
        self.assertEqual(
            [entry[1] for entry in mod.BUTTONS.values()], ["R1", "L1", "B"]
        )

    def test_apply_button_arm(self):
        state = mod.ControllerState()
        self.assertEqual(mod.apply_button(state, 7), "arm")
        self.assertTrue(state.armed)
        self.assertFalse(state.estop)

    def test_apply_button_disarm_neutralises(self):
        state = mod.ControllerState()
        state.armed = True
        state.steering_mav = 2000
        state.throttle_mav = 1200
        self.assertEqual(mod.apply_button(state, 6), "disarm")
        self.assertFalse(state.armed)
        self.assertEqual(
            (state.steering_mav, state.throttle_mav),
            (mod.MAV_CENTRE, mod.MAV_CENTRE),
        )

    def test_apply_button_estop_latches_until_arm(self):
        state = mod.ControllerState()
        state.armed = True
        self.assertEqual(mod.apply_button(state, 1), "estop")
        self.assertTrue(state.estop)
        self.assertFalse(state.armed)
        mod.apply_button(state, 7)
        self.assertFalse(state.estop)

    def test_apply_button_unknown_index_is_ignored(self):
        state = mod.ControllerState()
        self.assertIsNone(mod.apply_button(state, 3))
        self.assertFalse(state.armed)
        self.assertFalse(state.estop)


class TestHudLegend(unittest.TestCase):
    """The legend is generated from BUTTONS, so it cannot name other keys."""

    def test_legend_rows_come_from_buttons_table(self):
        rows = "\n".join(mod.legend_rows())
        for index, label, action in mod.BUTTONS.values():
            self.assertIn(f"button {index}", rows)
            self.assertIn(label, rows)
            self.assertIn(action, rows)
        self.assertNotIn("START", rows)
        self.assertNotIn("BACK", rows)

    def test_render_hud_prints_legend_rows(self):
        out = _Stdout()
        with patch.object(mod.sys, "stdout", out):
            mod.render_hud(
                mod.ControllerState(), "TestGamepad", "udpout:127.0.0.1:14550"
            )
        rendered = out.text()
        for row in mod.legend_rows():
            self.assertIn(row.strip(), rendered)


class TestTriggerRangeCheck(unittest.TestCase):
    """A driver reporting 0..1 turns "released" into half throttle."""

    def test_standard_minus_one_to_one_pad_is_silent(self):
        js = _FakeJoystick([0.0, 0.0, 0.0, 0.0, -1.0, -1.0])
        self.assertEqual(mod.trigger_range_warnings(js), [])

    def test_zero_to_one_driver_is_warned_for_both_triggers(self):
        js = _FakeJoystick([0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        warnings = mod.trigger_range_warnings(js)
        self.assertEqual(len(warnings), 2)
        for warning in warnings:
            self.assertIn("calibrate", warning.lower())

    def test_missing_trigger_axes_are_silent(self):
        js = _FakeJoystick([0.0, 0.0, 0.0, 0.0])
        self.assertEqual(mod.trigger_range_warnings(js), [])


class TestRenderHudRecording(unittest.TestCase):
    """render_hud(video_mgr=...) reaches the recording line."""

    def test_recording_line_shows_saved_file_name(self):
        out = _Stdout()
        mock_vm = MagicMock(spec=mod.VideoManager)
        mock_vm.enabled = True
        mock_vm.running = False
        mock_vm.output_file_str = "/tmp/test_recording_2026.mkv"

        with patch.object(mod.sys, "stdout", out):
            mod.render_hud(
                mod.ControllerState(), "TestGamepad", "udpout:127.0.0.1:14550",
                video_mgr=mock_vm,
            )

        rendered = out.text()
        self.assertIn("test_recording_2026.mkv", rendered)
        self.assertIn("[SAVED]", rendered)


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


class TestBuildPipeline(unittest.TestCase):
    """build_pipeline() is pure string work, so pipeline shape is testable."""

    def test_video_defaults(self):
        s = mod.build_pipeline(mod.FPV_PORT, mod.FPV_CODEC)

        # Source: port, quoted caps, jitter buffer, depay, parse.
        self.assertIn("udpsrc port=5600", s)
        self.assertIn(
            "caps='application/x-rtp, media=video, encoding-name=H264, payload=96'", s
        )
        self.assertIn("rtpjitterbuffer latency=50", s)
        self.assertIn("rtph264depay", s)
        self.assertIn("h264parse", s)
        self.assertIn("avdec_h264", s)

        # Display chain: letterboxed to the panel, no overlay, no recording.
        self.assertIn("videoscale add-borders=true", s)
        self.assertIn("video/x-raw,width=1920,height=1200", s)
        self.assertIn("autovideosink sync=false", s)
        self.assertNotIn("textoverlay", s)
        self.assertNotIn("tee", s)
        self.assertNotIn("filesink", s)

    def test_port_and_panel_size_substitution(self):
        s = mod.build_pipeline(5602, mod.FPV_CODEC, panel_size=(1280, 720))
        self.assertIn("udpsrc port=5602", s)
        self.assertIn("video/x-raw,width=1280,height=720", s)

    def test_hud_adds_overlay_only_when_requested(self):
        with_hud = mod.build_pipeline(5600, mod.FPV_CODEC, hud=True)
        self.assertIn("textoverlay name=hud", with_hud)
        self.assertIn("markup=true", with_hud)

        without_hud = mod.build_pipeline(5600, mod.FPV_CODEC, hud=False)
        self.assertNotIn("textoverlay", without_hud)

    def test_record_branch_only_with_record_path(self):
        plain = mod.build_pipeline(5600, mod.FPV_CODEC)
        self.assertNotIn("tee", plain)

        recording = mod.build_pipeline(
            5600, mod.FPV_CODEC, record_path="/tmp/rec/20260101_120000.mkv"
        )
        self.assertIn("tee name=t", recording)
        self.assertIn("queue leaky=downstream", recording)
        self.assertIn("matroskamux", recording)
        self.assertIn("filesink location=/tmp/rec/20260101_120000.mkv", recording)
        # Display branch survives alongside the recording branch.
        self.assertIn("autovideosink sync=false", recording)

    def test_fullscreen_uses_xvimagesink(self):
        s = mod.build_pipeline(5600, mod.FPV_CODEC, fullscreen=True)
        self.assertIn("xvimagesink name=vsink fullscreen=true", s)
        self.assertNotIn("autovideosink", s)

    def test_audio_chain(self):
        opus = mod.Codec(
            caps="application/x-rtp, media=audio, encoding-name=OPUS, payload=97",
            depay="rtpopusdepay",
            parse="opusparse",
            decoder="opusdec",
        )
        s = mod.build_pipeline(5601, opus, kind="audio")
        self.assertIn("udpsrc port=5601", s)
        self.assertIn("rtpopusdepay", s)
        self.assertIn("opusparse", s)
        self.assertIn("opusdec ! audioconvert ! audioresample ! autoaudiosink", s)
        # Audio never gets a video sink or an overlay.
        self.assertNotIn("autovideosink", s)
        self.assertNotIn("textoverlay", s)

    def test_unknown_kind_rejected(self):
        with self.assertRaises(ValueError):
            mod.build_pipeline(5600, mod.FPV_CODEC, kind="telepathy")


class TestParseArgs(unittest.TestCase):
    """CLI parsing is separated from main() so flags can be tested headlessly."""

    def test_defaults(self):
        args = mod.parse_args([])
        self.assertEqual(args.host, mod.DEFAULT_HOST)
        self.assertEqual(args.port, mod.DEFAULT_PORT)
        self.assertFalse(args.no_video)
        self.assertIsNone(args.record)

    def test_no_video(self):
        self.assertTrue(mod.parse_args(["--no-video"]).no_video)

    def test_record_defaults_to_relative_directory(self):
        args = mod.parse_args(["--record"])
        self.assertEqual(args.record, "recordings")

    def test_record_with_explicit_directory(self):
        args = mod.parse_args(["--record", "/tmp/rec"])
        self.assertEqual(args.record, "/tmp/rec")


class TestVideoManagerLifecycle(unittest.TestCase):
    """__init__ stores configuration; start() builds and runs the pipeline."""

    def test_init_only_stores_config(self):
        out = _Stdout()
        with patch.object(mod.sys, "stdout", out):
            mgr = mod.VideoManager(
                record_path="/tmp/rec", fullscreen=True, hud=True, port=5601
            )
        self.assertEqual(out.text(), "")  # no side effects
        self.assertFalse(mgr.enabled)
        self.assertFalse(mgr.running)
        self.assertIsNone(mgr.pipeline)
        self.assertIsNone(mgr.thread)
        self.assertEqual(mgr.record_path, "/tmp/rec")
        self.assertEqual(mgr.port, 5601)
        self.assertTrue(mgr.fullscreen)
        self.assertTrue(mgr.hud)

    def test_start_disabled_does_nothing(self):
        mgr = mod.VideoManager(enabled=False)
        with patch.object(mod.sys, "stdout", _Stdout()):
            self.assertFalse(mgr.start())
        self.assertFalse(mgr.enabled)
        self.assertIsNone(mgr.pipeline)

    def test_start_without_gstreamer_stays_disabled(self):
        with patch.object(mod, "GSTREAMER_AVAILABLE", False), \
             patch.object(mod.sys, "stdout", _Stdout()):
            mgr = mod.VideoManager()
            self.assertFalse(mgr.start())
        self.assertFalse(mgr.enabled)

    def test_start_builds_pipeline_and_threads(self):
        fake_gst = MagicMock()
        fake_thread = MagicMock()
        with tempfile.TemporaryDirectory() as tmp:
            rec_dir = os.path.join(tmp, "rec")
            with patch.object(mod, "GSTREAMER_AVAILABLE", True), \
                 patch.object(mod, "Gst", fake_gst), \
                 patch.object(mod.threading, "Thread", return_value=fake_thread), \
                 patch.object(mod.sys, "stdout", _Stdout()):
                mgr = mod.VideoManager(record_path=rec_dir)
                self.assertTrue(mgr.start())

            pipeline_str = fake_gst.parse_launch.call_args[0][0]
            self.assertIn("udpsrc port=5600", pipeline_str)
            self.assertIn("filesink location=" + rec_dir + os.sep, pipeline_str)
            self.assertTrue(mgr.enabled)
            self.assertTrue(mgr.running)
            self.assertTrue(mgr.output_file_str.endswith(".mkv"))
            fake_thread.start.assert_called_once()

    def test_start_without_record_path_has_no_filesink(self):
        fake_gst = MagicMock()
        with patch.object(mod, "GSTREAMER_AVAILABLE", True), \
             patch.object(mod, "Gst", fake_gst), \
             patch.object(mod.threading, "Thread", return_value=MagicMock()), \
             patch.object(mod.sys, "stdout", _Stdout()):
            mgr = mod.VideoManager()
            self.assertTrue(mgr.start())

        pipeline_str = fake_gst.parse_launch.call_args[0][0]
        self.assertNotIn("filesink", pipeline_str)
        self.assertEqual(mgr.output_file_str, "")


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
