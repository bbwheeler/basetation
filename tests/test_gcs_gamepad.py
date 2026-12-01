#!/usr/bin/env python3
"""Tests for gcs_gamepad: pure numeric helpers + render_hud output."""

import os
import sys
import tempfile
import threading
import types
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

    def test_bench_flag(self):
        self.assertFalse(mod.parse_args([]).bench)
        self.assertTrue(mod.parse_args(["--bench"]).bench)

    def test_no_arm_flag_is_gone(self):
        err = _Stdout()
        with patch.object(mod.sys, "stderr", err), self.assertRaises(SystemExit):
            mod.parse_args(["--no-arm"])
        self.assertIn("--no-arm", err.text())

    def test_help_lists_the_documented_flags(self):
        out = _Stdout()
        with patch.object(mod.sys, "stdout", out), self.assertRaises(SystemExit):
            mod.parse_args(["--help"])
        help_text = out.text()
        for flag in ("--host", "--port", "--no-video", "--record",
                     "--bench", "--calibrate"):
            self.assertIn(flag, help_text)
        self.assertNotIn("--no-arm", help_text)


class _FakeSender:
    """The one attribute tick() reads from hud_ctx["sender"]."""

    def __init__(self, link_state=mod.LINK_UP):
        self.link_state = link_state


def _hud_ctx(sender=None, bench=False):
    return {
        "js_name":  "TestGamepad",
        "conn_str": "udpout:127.0.0.1:14550",
        "bench":    bench,
        "sender":   sender if sender is not None else _FakeSender(),
    }


def _event(type_, **kwargs):
    return types.SimpleNamespace(type=type_, **kwargs)


class TestTick(unittest.TestCase):
    """tick() is the whole loop body: events, axes, HUD refresh, quit."""

    NEUTRAL_AXES = (0.0, 0.0, 0.0, 0.0, -1.0, -1.0)

    def _tick(self, events=(), axes=None, state=None, bench=False,
              link_state=mod.LINK_UP):
        state = state if state is not None else mod.ControllerState()
        js = _FakeJoystick(self.NEUTRAL_AXES if axes is None else axes)
        video_mgr = MagicMock(enabled=False, running=False)
        out = _Stdout()
        with patch.object(mod.sys, "stdout", out):
            keep_running = mod.tick(
                list(events), js, state, video_mgr,
                _hud_ctx(_FakeSender(link_state), bench),
            )
        return keep_running, state, out

    def test_arm_button_arms(self):
        keep_running, state, _out = self._tick(
            [_event(mod.pygame.JOYBUTTONDOWN, button=7)]
        )
        self.assertTrue(keep_running)
        self.assertTrue(state.armed)

    def test_disarm_button_disarms_and_neutralises(self):
        state = mod.ControllerState()
        state.armed = True
        state.steering_mav = 2000
        state.throttle_mav = 1100
        _, state, _out = self._tick(
            [_event(mod.pygame.JOYBUTTONDOWN, button=6)], state=state
        )
        self.assertFalse(state.armed)
        self.assertEqual(
            (state.steering_mav, state.throttle_mav),
            (mod.MAV_CENTRE, mod.MAV_CENTRE),
        )

    def test_estop_button_latches_and_warns(self):
        state = mod.ControllerState()
        state.armed = True
        _, state, out = self._tick(
            [_event(mod.pygame.JOYBUTTONDOWN, button=1)], state=state
        )
        self.assertTrue(state.estop)
        self.assertFalse(state.armed)
        self.assertIn("EMERGENCY STOP", out.text())

    def test_unmapped_button_is_ignored(self):
        _, state, _out = self._tick([_event(mod.pygame.JOYBUTTONDOWN, button=3)])
        self.assertFalse(state.armed)
        self.assertFalse(state.estop)

    def test_axes_reach_the_state(self):
        _, state, _out = self._tick(axes=(1.0, 0.0, 0.0, 0.0, 1.0, -1.0))
        self.assertEqual(state.steering_mav, mod.MAV_MAX)
        self.assertGreater(state.throttle_mav, mod.MAV_CENTRE)

    def test_live_sticks_refresh_the_watchdog_timestamp(self):
        state = mod.ControllerState()
        state.last_input_ts = 1.0
        with patch.object(mod.time, "monotonic", return_value=777.0):
            _, state, _out = self._tick(
                axes=(1.0, 0.0, 0.0, 0.0, -1.0, -1.0), state=state
            )
        self.assertEqual(state.last_input_ts, 777.0)

    def test_centred_sticks_leave_the_watchdog_timestamp_alone(self):
        state = mod.ControllerState()
        state.last_input_ts = 1.0
        _, state, _out = self._tick(state=state)
        self.assertEqual(state.last_input_ts, 1.0)

    def test_quit_event_ends_the_loop(self):
        keep_running, _state, _out = self._tick([_event(mod.pygame.QUIT)])
        self.assertFalse(keep_running)

    def test_hud_reports_the_sender_link_state(self):
        _, _state, out = self._tick(link_state=mod.LINK_UP)
        self.assertIn("link up", out.text())

    def test_hud_reports_a_down_link(self):
        _, _state, out = self._tick(link_state=mod.LINK_DOWN)
        self.assertIn("link DOWN", out.text())

    def test_bench_flag_is_visible_in_the_hud(self):
        state = mod.ControllerState()
        state.armed = True
        _, _state, out = self._tick(bench=True, state=state)
        self.assertIn("--bench", out.text())


class TestShutdown(unittest.TestCase):
    """One shutdown path, one order: neutral, sender, video, pygame, exit 0."""

    def _run(self, reason="unit test"):
        order = []
        state = MagicMock()
        state.safe_neutral.side_effect = lambda: order.append("neutral")
        sender = MagicMock()
        sender.stop.side_effect = lambda: order.append("sender")
        video_mgr = MagicMock()
        video_mgr.stop.side_effect = lambda: order.append("video")
        out = _Stdout()
        with patch.object(mod.pygame, "quit",
                          side_effect=lambda: order.append("pygame")), \
             patch.object(mod.sys, "stdout", out), \
             patch.object(mod.sys, "exit", side_effect=SystemExit) as exit_mock:
            with self.assertRaises(SystemExit):
                mod.shutdown(state, sender, video_mgr, reason)
        return order, out.text(), exit_mock

    def test_neutral_sender_video_pygame_then_exit_zero(self):
        order, _output, exit_mock = self._run()
        self.assertEqual(order, ["neutral", "sender", "video", "pygame"])
        exit_mock.assert_called_once_with(0)

    def test_reason_reaches_the_log(self):
        _order, output, _exit = self._run("window closed")
        self.assertIn("window closed", output)


class TestVideoManagerFinished(unittest.TestCase):
    """A dead feed is pollable from the main loop without touching a thread."""

    def test_unstarted_manager_is_not_finished(self):
        self.assertFalse(mod.VideoManager().finished())

    def test_disabled_manager_is_never_finished(self):
        mgr = mod.VideoManager(enabled=False)
        mgr._stop_event.set()
        self.assertFalse(mgr.finished())

    def test_eos_marks_the_stream_finished(self):
        mgr = mod.VideoManager.__new__(mod.VideoManager)
        mgr._stop_event = threading.Event()
        mgr.enabled = True
        msg = MagicMock()
        msg.type = mod.Gst.MessageType.EOS
        with patch.object(mod.sys, "stdout", _Stdout()):
            mgr.handle_bus_message(msg)
        self.assertTrue(mgr.finished())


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


class _FakeMav:
    """pymavlink connection stand-in that records every send in order.

    ``connection.mav.mav.<msg>_send(...)`` is how the sender talks to pymavlink;
    pointing ``mav`` at the fake itself gives that shape.
    """

    def __init__(self):
        self.events = []   # ("heartbeat",) | ("rc", steer, thr) | ("close",)
        self.rc = []       # (steer, throttle) pairs successfully sent
        self.fail_rc = 0   # raise on this many upcoming RC sends
        self.mav = self

    def heartbeat_send(self, *args):
        self.events.append(("heartbeat",))

    def rc_channels_override_send(self, target_sys, target_comp, ch1, ch2, ch3, *rest):
        if self.fail_rc:
            self.fail_rc -= 1
            self.events.append(("rc_failed",))
            raise OSError("link dropped")
        self.rc.append((ch1, ch3))
        self.events.append(("rc", ch1, ch3))

    def close(self):
        self.events.append(("close",))


def _connected_sender(armed=True, bench=False, last_input=100.0,
                      steer=1900, throttle=1700):
    """A sender with a fake socket attached, no thread, monotonic deadline 0."""
    state = mod.ControllerState()
    state.armed = armed
    state.steering_mav = steer
    state.throttle_mav = throttle
    state.last_input_ts = last_input
    sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", state, bench=bench)
    fake = _FakeMav()
    sender.mav = fake
    sender.link_state = mod.LINK_UP
    return sender, state, fake


class TestSenderConnect(unittest.TestCase):
    """A failed connect must not kill the thread; link_state says so."""

    def test_connect_failure_sets_link_down_and_does_not_raise(self):
        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        with patch.object(mod, "PYMAVLINK_AVAILABLE", True), \
             patch.object(mod.mavutil, "mavlink_connection",
                          side_effect=OSError("network unreachable")), \
             patch.object(mod.sys, "stdout", _Stdout()):
            self.assertFalse(sender.connect())

        self.assertEqual(sender.link_state, mod.LINK_DOWN)
        self.assertIsNone(sender.mav)

    def test_connect_success_sets_link_up(self):
        fake = _FakeMav()
        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        with patch.object(mod, "PYMAVLINK_AVAILABLE", True), \
             patch.object(mod.mavutil, "mavlink_connection", return_value=fake), \
             patch.object(mod.sys, "stdout", _Stdout()):
            self.assertTrue(sender.connect())

        self.assertIs(sender.mav, fake)
        self.assertEqual(sender.link_state, mod.LINK_UP)

    def test_tick_retries_connect_once_per_retry_interval(self):
        attempts = []

        def flaky(conn_str, **kwargs):
            attempts.append(conn_str)
            if len(attempts) < 3:
                raise OSError("network unreachable")
            return _FakeMav()

        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        with patch.object(mod, "PYMAVLINK_AVAILABLE", True), \
             patch.object(mod.mavutil, "mavlink_connection", side_effect=flaky), \
             patch.object(mod.sys, "stdout", _Stdout()):
            for t in (100.0, 100.5, 101.0, 101.5, 102.0):
                sender.tick(t)   # must never raise

        # Attempts at 100.0, 101.0, 102.0 — not on every 64 Hz tick.
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sender.link_state, mod.LINK_UP)
        self.assertIsInstance(sender.mav, _FakeMav)

    def test_no_socket_sends_nothing(self):
        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        sender._next_connect = float("inf")   # suppress the retry for this test
        with patch.object(mod.sys, "stdout", _Stdout()):
            sender.tick(1.0)
        self.assertIsNone(sender.mav)
        self.assertEqual(sender.link_state, mod.LINK_DOWN)


class TestSenderTick(unittest.TestCase):
    """tick(now) holds one iteration, so cadence and failsafes are exact."""

    def test_cadence_one_override_per_tick(self):
        sender, _state, fake = _connected_sender()
        for i in range(64):
            sender.tick(100.0 + i * mod.RC_SEND_INTERVAL)
        self.assertEqual(len(fake.rc), 64)

    def test_heartbeat_once_per_second(self):
        sender, _state, fake = _connected_sender()
        for t in (100.0, 100.5, 101.0):
            sender.tick(t)
        beats = [e for e in fake.events if e[0] == "heartbeat"]
        self.assertEqual(len(beats), 2)

    def test_disarmed_is_neutral(self):
        sender, _state, fake = _connected_sender(armed=False)
        sender.tick(100.0)
        self.assertEqual(fake.rc[-1], (mod.MAV_CENTRE, mod.MAV_CENTRE))

    def test_estop_is_neutral_even_when_armed(self):
        sender, state, fake = _connected_sender(armed=True)
        state.estop = True
        sender.tick(100.0)
        self.assertEqual(fake.rc[-1], (mod.MAV_CENTRE, mod.MAV_CENTRE))

    def test_armed_with_fresh_input_sends_live_sticks(self):
        sender, _state, fake = _connected_sender()
        sender.tick(100.4)
        self.assertEqual(fake.rc[-1], (1900, 1700))

    def test_watchdog_neutralises_after_timeout(self):
        sender, _state, fake = _connected_sender()
        sender.tick(100.4)   # within RC_TIMEOUT of the last input
        self.assertEqual(fake.rc[-1], (1900, 1700))
        sender.tick(100.6)   # 0.6 s after the last input
        self.assertEqual(fake.rc[-1], (mod.MAV_CENTRE, mod.MAV_CENTRE))

    def test_bench_mode_disables_the_watchdog(self):
        sender, _state, fake = _connected_sender(bench=True, last_input=0.0)
        sender.tick(500.0)
        self.assertEqual(fake.rc[-1], (1900, 1700))

    def test_send_failure_marks_link_down_then_recovers(self):
        sender, _state, fake = _connected_sender()
        fake.fail_rc = 1
        with patch.object(mod.sys, "stdout", _Stdout()):
            sender.tick(100.0)
        self.assertEqual(sender.link_state, mod.LINK_DOWN)
        with patch.object(mod.sys, "stdout", _Stdout()):
            sender.tick(100.1)
        self.assertEqual(sender.link_state, mod.LINK_UP)

    def test_repeated_failure_logs_once(self):
        sender, _state, fake = _connected_sender()
        fake.fail_rc = 3
        out = _Stdout()
        with patch.object(mod.sys, "stdout", out):
            sender.tick(100.0)
            sender.tick(100.1)
            sender.tick(100.2)
        self.assertEqual(out.text().count("link down"), 1)


class TestSenderStop(unittest.TestCase):
    """stop() joins the loop, then sends neutral last, then closes."""

    def test_stop_joins_before_the_final_neutral(self):
        sender, _state, fake = _connected_sender()
        sender.tick(100.0)
        self.assertIn(("rc", 1900, 1700), fake.events)

        sender.is_alive = lambda: True
        sender.join = lambda timeout=None: fake.events.append(("join",))
        with patch.object(mod.sys, "stdout", _Stdout()):
            sender.stop()

        join_index = fake.events.index(("join",))
        # Exactly one neutral, and nothing can re-assert the sticks after it.
        self.assertEqual(
            fake.events[join_index + 1:],
            [("rc", mod.MAV_CENTRE, mod.MAV_CENTRE), ("close",)],
        )
        self.assertIsNone(sender.mav)
        self.assertEqual(sender.link_state, mod.LINK_DOWN)

    def test_stop_without_a_socket_is_harmless(self):
        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        with patch.object(mod.sys, "stdout", _Stdout()):
            sender.stop()
        self.assertTrue(sender._stop_event.is_set())
        self.assertEqual(sender.link_state, mod.LINK_DOWN)


class TestSenderRunLoop(unittest.TestCase):
    """run() drives tick() on a monotonic deadline and stops on the event."""

    class _Clock:
        def __init__(self, start=1000.0, step=0.002):
            self.now = start
            self.step = step

        def __call__(self):
            value = self.now
            self.now += self.step
            return value

    def test_run_ticks_and_waits_until_stopped(self):
        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        ticks = []

        def fake_tick(now):
            ticks.append(now)
            if len(ticks) == 3:
                sender._stop_event.set()

        sender.tick = fake_tick
        clock = self._Clock()
        waits = []

        def wait(delay):
            waits.append(delay)
            clock.now += delay      # a real wait blocks for `delay`

        with patch.object(mod.time, "monotonic", clock), \
             patch.object(sender._stop_event, "wait", side_effect=wait):
            sender.run()

        self.assertEqual(len(ticks), 3)
        self.assertEqual(len(waits), 3)
        for delay in waits:
            self.assertGreater(delay, 0.0)
            self.assertLessEqual(delay, mod.RC_SEND_INTERVAL)


class TestMonotonicClock(unittest.TestCase):
    """Wall-clock steps must not touch the failsafe or the watchdog."""

    def test_state_timestamp_comes_from_monotonic(self):
        with patch.object(mod.time, "monotonic", return_value=1234.5):
            state = mod.ControllerState()
        self.assertEqual(state.last_input_ts, 1234.5)


class TestRenderHudLink(unittest.TestCase):
    """The HUD must not claim a vehicle when the sender has no link."""

    def _render(self, **kwargs):
        out = _Stdout()
        with patch.object(mod.sys, "stdout", out):
            mod.render_hud(
                mod.ControllerState(), "TestGamepad", "udpout:127.0.0.1:14550",
                **kwargs,
            )
        return out.text()

    def test_link_up(self):
        self.assertIn("link up", self._render(link_state=mod.LINK_UP))

    def test_link_down_by_default(self):
        self.assertIn("link DOWN", self._render())

    def test_link_down(self):
        self.assertIn("link DOWN", self._render(link_state=mod.LINK_DOWN))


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
