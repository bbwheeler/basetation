#!/usr/bin/env python3
"""Pipeline builder, VideoManager, main-loop tick, shutdown and CLI parsing."""

import os
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import FakeJoystick, Stdout

import gcs_gamepad as mod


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
        with patch.object(mod.sys, "stdout", Stdout()):
            self.assertFalse(mgr.handle_bus_message(msg))
        self.assertTrue(mgr._stop_event.is_set())

    def test_error_stops_stream(self):
        mgr = self._manager()
        msg = MagicMock()
        msg.type = mod.Gst.MessageType.ERROR
        msg.parse_error.return_value = ("boom", "debug info")
        with patch.object(mod.sys, "stdout", Stdout()):
            self.assertFalse(mgr.handle_bus_message(msg))
        self.assertTrue(mgr._stop_event.is_set())

    def test_other_or_missing_message_continues(self):
        mgr = self._manager()
        self.assertTrue(mgr.handle_bus_message(None))
        msg = MagicMock()
        msg.type = mod.Gst.MessageType.STATE_CHANGED
        self.assertTrue(mgr.handle_bus_message(msg))
        self.assertFalse(mgr._stop_event.is_set())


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
        with patch.object(mod.sys, "stdout", Stdout()):
            mgr.handle_bus_message(msg)
        self.assertTrue(mgr.finished())


class TestVideoManagerLifecycle(unittest.TestCase):
    """__init__ stores configuration; start() builds and runs the pipeline."""

    def test_init_only_stores_config(self):
        out = Stdout()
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
        with patch.object(mod.sys, "stdout", Stdout()):
            self.assertFalse(mgr.start())
        self.assertFalse(mgr.enabled)
        self.assertIsNone(mgr.pipeline)

    def test_start_without_gstreamer_stays_disabled(self):
        with patch.object(mod, "GSTREAMER_AVAILABLE", False), \
             patch.object(mod.sys, "stdout", Stdout()):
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
                 patch.object(mod.sys, "stdout", Stdout()):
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
             patch.object(mod.sys, "stdout", Stdout()):
            mgr = mod.VideoManager()
            self.assertTrue(mgr.start())

        pipeline_str = fake_gst.parse_launch.call_args[0][0]
        self.assertNotIn("filesink", pipeline_str)
        self.assertEqual(mgr.output_file_str, "")


class TestTick(unittest.TestCase):
    """tick() is the whole loop body: events, axes, HUD refresh, quit."""

    NEUTRAL_AXES = (0.0, 0.0, 0.0, 0.0, -1.0, -1.0)

    def _tick(self, events=(), axes=None, state=None, bench=False,
              link_state=mod.LINK_UP):
        state = state if state is not None else mod.ControllerState()
        js = FakeJoystick(self.NEUTRAL_AXES if axes is None else axes)
        video_mgr = MagicMock(enabled=False, running=False)
        out = Stdout()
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
        out = Stdout()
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
        err = Stdout()
        with patch.object(mod.sys, "stderr", err), self.assertRaises(SystemExit):
            mod.parse_args(["--no-arm"])
        self.assertIn("--no-arm", err.text())

    def test_help_lists_the_documented_flags(self):
        out = Stdout()
        with patch.object(mod.sys, "stdout", out), self.assertRaises(SystemExit):
            mod.parse_args(["--help"])
        help_text = out.text()
        for flag in ("--host", "--port", "--no-video", "--record",
                     "--bench", "--calibrate"):
            self.assertIn(flag, help_text)
        self.assertNotIn("--no-arm", help_text)


if __name__ == "__main__":
    unittest.main()
