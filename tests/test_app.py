#!/usr/bin/env python3
"""Pipeline builder, VideoManager, main-loop tick, shutdown and CLI parsing."""

import os
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import MagicMock, call, patch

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

    def test_defaults_come_from_the_panel_and_font_constants(self):
        s = mod.build_pipeline(5600, mod.FPV_CODEC, hud=True)
        self.assertEqual(mod.PANEL_SIZE, (1920, 1200))
        self.assertEqual(mod.HUD_FONT, "Sans 30")
        self.assertIn(
            f"video/x-raw,width={mod.PANEL_SIZE[0]},height={mod.PANEL_SIZE[1]}", s
        )
        self.assertIn(f'font-desc="{mod.HUD_FONT}"', s)

    def test_overlay_font_follows_the_hud_font_constant(self):
        with patch.object(mod, "HUD_FONT", "Sans 26"):
            s = mod.build_pipeline(5600, mod.FPV_CODEC, hud=True)
        self.assertIn('font-desc="Sans 26"', s)

    def test_letterbox_caps_precede_overlay_and_sink(self):
        # 1280x720 and 1920x1080 inputs both reach the same add-borders caps,
        # so neither is stretched: the chain is input-resolution independent.
        s = mod.build_pipeline(5600, mod.FPV_CODEC, hud=True)
        self.assertIn("videoscale add-borders=true", s)
        self.assertLess(s.index("add-borders=true"), s.index("textoverlay"))
        self.assertLess(
            s.index("video/x-raw,width=1920,height=1200"),
            s.index("textoverlay"),
        )
        self.assertLess(s.index("textoverlay"), s.index("autovideosink"))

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

    def test_overlay_follows_scaling_and_precedes_the_sink(self):
        s = mod.build_pipeline(5600, mod.FPV_CODEC, hud=True)
        self.assertLess(s.index("videoscale"), s.index("textoverlay"))
        self.assertLess(s.index("textoverlay"), s.index("autovideosink"))

    def test_record_and_overlay_coexist(self):
        s = mod.build_pipeline(
            5600, mod.FPV_CODEC, hud=True, record_path="/tmp/a.mkv"
        )
        for element in ("tee name=t", "textoverlay name=hud",
                        "matroskamux", "filesink location=/tmp/a.mkv"):
            self.assertIn(element, s)


class TestStreamTables(unittest.TestCase):
    """Section 5: one codec table and one default stream table drive building."""

    def test_codec_table_covers_the_three_wfb_ng_codecs(self):
        self.assertEqual(set(mod.CODECS), {"h264", "h265", "opus"})

        h264 = mod.CODECS["h264"]
        self.assertIn("encoding-name=H264", h264.caps)
        self.assertIn("payload=96", h264.caps)
        self.assertEqual(
            (h264.depay, h264.parse, h264.decoder),
            ("rtph264depay", "h264parse", "avdec_h264"),
        )

        h265 = mod.CODECS["h265"]
        self.assertIn("encoding-name=H265", h265.caps)
        self.assertIn("payload=98", h265.caps)
        self.assertEqual(
            (h265.depay, h265.parse, h265.decoder),
            ("rtph265depay", "h265parse", "avdec_h265"),
        )

        opus = mod.CODECS["opus"]
        self.assertIn("media=audio", opus.caps)
        self.assertIn("payload=97", opus.caps)
        self.assertEqual(
            (opus.depay, opus.parse, opus.decoder),
            ("rtpopusdepay", "opusparse", "opusdec"),
        )

    def test_default_streams_is_the_one_fpv_video(self):
        self.assertEqual(list(mod.STREAMS), ["fpv"])
        fpv = mod.STREAMS["fpv"]
        self.assertEqual(fpv.name, "fpv")
        self.assertEqual(fpv.port, mod.FPV_PORT)
        self.assertEqual((fpv.codec, fpv.kind), ("h264", "video"))
        self.assertTrue(fpv.display)
        self.assertEqual(mod.FPV_CODEC, mod.CODECS["h264"])


class TestParseStreamSpec(unittest.TestCase):
    """--stream NAME:PORT:CODEC:KIND[:display] is validated before any wiring."""

    def test_video_stream_with_display(self):
        spec = mod.parse_stream_spec("rear:5602:h264:video:display")
        self.assertEqual(spec, mod.StreamSpec("rear", 5602, "h264", "video", True))

    def test_video_stream_without_display_is_constructed_but_not_shown(self):
        spec = mod.parse_stream_spec("rear:5602:h264:video")
        self.assertFalse(spec.display)

    def test_audio_stream_needs_no_display_flag(self):
        spec = mod.parse_stream_spec("audio:5601:opus:audio")
        self.assertEqual(
            (spec.name, spec.port, spec.codec, spec.kind),
            ("audio", 5601, "opus", "audio"),
        )
        # display is video-only. Audio always plays and never asks for an
        # overlay or a window, so the field stays False.
        self.assertFalse(spec.display)

    def test_rejects_malformed_specs(self):
        for text in (
            "bogus",
            "rear:5602:h264",
            "rear:5602:h264:video:display:extra",
            ":5602:h264:video",
            "rear:notaport:h264:video",
            "rear:0:h264:video",
            "rear:65536:h264:video",
            "rear:5602:vp9:video",
            "rear:5602:h264:telepathy",
            "rear:5602:h264:video:preview",
            "audio:5601:opus:audio:display",
            "rear:5602:opus:video",
        ):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    mod.parse_stream_spec(text)


class TestStreamFlags(unittest.TestCase):
    """The repeatable --stream flag parses into StreamSpec objects."""

    def test_no_stream_flag_is_none(self):
        self.assertIsNone(mod.parse_args([]).stream)

    def test_repeated_flags_are_all_parsed_in_order(self):
        args = mod.parse_args([
            "--stream", "audio:5601:opus:audio",
            "--stream", "rear:5602:h264:video:display",
        ])
        self.assertEqual([s.name for s in args.stream], ["audio", "rear"])
        self.assertEqual(args.stream[1].port, 5602)

    def test_malformed_stream_is_rejected_by_the_parser(self):
        err = Stdout()
        with patch.object(mod.sys, "stderr", err), \
             self.assertRaises(SystemExit):
            mod.parse_args(["--stream", "bogus"])
        self.assertIn("--stream", err.text())


class TestResolveStreams(unittest.TestCase):
    """Stream flags add to the default table; a known name replaces in place."""

    def test_default_is_the_fpv_table_entry(self):
        streams = mod.resolve_streams(mod.parse_args([]))
        self.assertEqual(list(streams), ["fpv"])
        self.assertEqual(streams["fpv"], mod.STREAMS["fpv"])

    def test_flags_add_entries_after_the_default(self):
        streams = mod.resolve_streams(mod.parse_args([
            "--stream", "audio:5601:opus:audio",
            "--stream", "rear:5602:h265:video:display",
        ]))
        self.assertEqual(list(streams), ["fpv", "audio", "rear"])
        self.assertEqual(streams["rear"].codec, "h265")

    def test_same_name_replaces_the_entry_in_place(self):
        streams = mod.resolve_streams(mod.parse_args([
            "--stream", "fpv:5610:h265:video:display",
        ]))
        self.assertEqual(list(streams), ["fpv"])
        self.assertEqual(streams["fpv"].port, 5610)
        self.assertEqual(streams["fpv"].codec, "h265")


class TestBuildStreamPipeline(unittest.TestCase):
    """build_stream_pipeline() resolves the codec table and forwards options."""

    def test_fpv_default_matches_the_plain_builder(self):
        self.assertEqual(
            mod.build_stream_pipeline(mod.STREAMS["fpv"], hud=True),
            mod.build_pipeline(mod.FPV_PORT, mod.FPV_CODEC, hud=True),
        )

    def test_h265_stream_uses_the_h265_elements(self):
        spec = mod.parse_stream_spec("rear:5602:h265:video:display")
        s = mod.build_stream_pipeline(spec)
        self.assertIn("udpsrc port=5602", s)
        self.assertIn("encoding-name=H265", s)
        self.assertIn("payload=98", s)
        self.assertIn("rtph265depay ! h265parse", s)
        self.assertIn("avdec_h265", s)
        self.assertIn("autovideosink sync=false", s)

    OPUS_CHAIN = (
        "udpsrc port=5601 "
        "caps='application/x-rtp, media=audio, encoding-name=OPUS, payload=97' "
        "! rtpjitterbuffer latency=50 ! rtpopusdepay ! opusparse ! opusdec "
        "! audioconvert ! audioresample ! autoaudiosink"
    )

    def test_opus_stream_is_exactly_the_documented_audio_chain(self):
        spec = mod.parse_stream_spec("audio:5601:opus:audio")
        self.assertEqual(mod.build_stream_pipeline(spec), self.OPUS_CHAIN)

    def test_audio_ignores_hud_fullscreen_and_panel_options(self):
        spec = mod.parse_stream_spec("audio:5601:opus:audio")
        s = mod.build_stream_pipeline(
            spec, hud=True, fullscreen=True, panel_size=(640, 480)
        )
        self.assertEqual(s, self.OPUS_CHAIN)

    def test_audio_is_never_faked_even_without_display(self):
        # Audio does not use the display field. Constructing it with
        # display=False must still play through autoaudiosink, never fakesink.
        s = mod.build_pipeline(
            5601, mod.CODECS["opus"], kind="audio",
            display=False, hud=True, fullscreen=True,
        )
        self.assertEqual(s, self.OPUS_CHAIN)

    def test_video_without_display_drops_packets_without_decoding(self):
        spec = mod.parse_stream_spec("rear:5602:h264:video")
        s = mod.build_stream_pipeline(spec, hud=True)
        self.assertIn("rtph264depay ! h264parse", s)
        self.assertIn("fakesink", s)
        for element in ("avdec_h264", "textoverlay", "videosink", "tee"):
            self.assertNotIn(element, s)

    def test_record_path_reaches_the_fpv_pipeline(self):
        s = mod.build_stream_pipeline(
            mod.STREAMS["fpv"], record_path="/tmp/rec.mkv"
        )
        self.assertIn("filesink location=/tmp/rec.mkv", s)

    def test_unknown_codec_is_rejected(self):
        with self.assertRaises(ValueError):
            mod.build_stream_pipeline(mod.StreamSpec("x", 5600, "vp9", "video", False))


class TestBuildStreamManagers(unittest.TestCase):
    """One VideoManager per stream: --record/--fullscreen are FPV only."""

    def _managers(self, *argv, **opts):
        streams = mod.resolve_streams(mod.parse_args(list(argv)))
        return mod.build_stream_managers(streams, **opts)

    def test_default_is_one_fpv_manager_with_hud(self):
        managers = self._managers()
        self.assertEqual(list(managers), ["fpv"])
        fpv = managers["fpv"]
        self.assertTrue(fpv.requested)
        self.assertTrue(fpv.hud)
        self.assertIsNone(fpv.record_path)
        self.assertFalse(fpv.fullscreen)
        self.assertEqual(fpv.spec, mod.STREAMS["fpv"])

    def test_record_and_fullscreen_are_fpv_only(self):
        managers = self._managers(
            "--stream", "rear:5602:h264:video:display",
            record_path="/tmp/rec", fullscreen=True,
        )
        self.assertEqual(managers["fpv"].record_path, "/tmp/rec")
        self.assertTrue(managers["fpv"].fullscreen)
        self.assertIsNone(managers["rear"].record_path)
        self.assertFalse(managers["rear"].fullscreen)
        self.assertTrue(managers["rear"].hud)

    def test_no_video_disables_video_streams_but_not_audio(self):
        managers = self._managers(
            "--stream", "audio:5601:opus:audio",
            video_enabled=False, record_path=None, fullscreen=False,
        )
        self.assertFalse(managers["fpv"].requested)
        self.assertFalse(managers["fpv"].hud)
        self.assertTrue(managers["audio"].requested)
        self.assertFalse(managers["audio"].hud)

    def _start_pipelines(self, *argv, **opts):
        """Build and start every manager with stubbed GStreamer."""
        managers = self._managers(*argv, **opts)
        fake_gst = MagicMock()
        with patch.object(mod, "GSTREAMER_AVAILABLE", True), \
             patch.object(mod, "Gst", fake_gst), \
             patch.object(mod.threading, "Thread", return_value=MagicMock()), \
             patch.object(mod.sys, "stdout", Stdout()):
            started = [mgr.start() for mgr in managers.values()]
        built = [c.args[0] for c in fake_gst.parse_launch.call_args_list]
        return managers, started, built

    def test_documented_audio_flag_builds_only_the_audio_chain(self):
        managers, started, built = self._start_pipelines(
            "--stream", "audio:5601:opus:audio"
        )
        self.assertEqual(list(managers), ["fpv", "audio"])
        self.assertEqual(started, [True, True])
        self.assertEqual(built[1], TestBuildStreamPipeline.OPUS_CHAIN)
        # The default FPV stream is unchanged: video, HUD and videosink only.
        self.assertIn("textoverlay name=hud", built[0])
        self.assertIn("autovideosink sync=false", built[0])
        self.assertNotIn("autoaudiosink", built[0])
        self.assertFalse(managers["audio"].hud)

    def test_no_video_still_starts_the_audio_stream(self):
        managers, started, built = self._start_pipelines(
            "--stream", "audio:5601:opus:audio", video_enabled=False
        )
        self.assertFalse(managers["fpv"].requested)
        self.assertEqual(started, [False, True])
        self.assertEqual(built, [TestBuildStreamPipeline.OPUS_CHAIN])

    def test_undisplayed_video_stream_has_no_hud(self):
        managers = self._managers("--stream", "rear:5602:h264:video")
        self.assertTrue(managers["rear"].requested)
        self.assertFalse(managers["rear"].hud)
        self.assertFalse(managers["rear"].spec.display)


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
        spec = mod.StreamSpec("rear", 5601, "h265", "video", True)
        with patch.object(mod.sys, "stdout", out):
            mgr = mod.VideoManager(
                spec, record_path="/tmp/rec", fullscreen=True, hud=True
            )
        self.assertEqual(out.text(), "")  # no side effects
        self.assertFalse(mgr.enabled)
        self.assertFalse(mgr.running)
        self.assertIsNone(mgr.pipeline)
        self.assertIsNone(mgr.thread)
        self.assertEqual(mgr.record_path, "/tmp/rec")
        self.assertEqual(mgr.port, 5601)
        self.assertEqual(mgr.spec, spec)
        self.assertTrue(mgr.fullscreen)
        self.assertTrue(mgr.hud)
        self.assertEqual(mgr.panel_size, mod.PANEL_SIZE)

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

    def test_start_parse_failure_leaves_manager_disabled(self):
        fake_gst = MagicMock()
        fake_gst.parse_launch.side_effect = RuntimeError("no such element")
        with patch.object(mod, "GSTREAMER_AVAILABLE", True), \
             patch.object(mod, "Gst", fake_gst), \
             patch.object(mod.sys, "stdout", Stdout()):
            mgr = mod.VideoManager()
            self.assertFalse(mgr.start())
        self.assertFalse(mgr.enabled)
        self.assertFalse(mgr.running)
        self.assertIsNone(mgr.thread)

    def test_gst_init_failure_falls_back_to_the_terminal(self):
        # gi can be installed while the GStreamer system libraries are
        # missing: Gst.init raises, and that must not kill main() with a
        # traceback — the terminal HUD takes over instead.
        fake_gst = MagicMock()
        fake_gst.init.side_effect = ValueError("Library 'gstreamer-1.0' not found")
        out = Stdout()
        with patch.object(mod, "GSTREAMER_AVAILABLE", True), \
             patch.object(mod, "Gst", fake_gst), \
             patch.object(mod.sys, "stdout", out):
            mgr = mod.VideoManager()
            self.assertFalse(mgr.start())
        self.assertFalse(mgr.enabled)
        self.assertIn("GStreamer", out.text())

    def test_start_passes_hud_and_fullscreen_options_to_the_pipeline(self):
        fake_gst = MagicMock()
        with patch.object(mod, "GSTREAMER_AVAILABLE", True), \
             patch.object(mod, "Gst", fake_gst), \
             patch.object(mod.threading, "Thread", return_value=MagicMock()), \
             patch.object(mod.sys, "stdout", Stdout()):
            mgr = mod.VideoManager(
                fullscreen=True, hud=True, panel_size=(1280, 720)
            )
            self.assertTrue(mgr.start())

        pipeline_str = fake_gst.parse_launch.call_args[0][0]
        self.assertIn("textoverlay name=hud", pipeline_str)
        self.assertIn("xvimagesink name=vsink fullscreen=true", pipeline_str)
        self.assertIn("video/x-raw,width=1280,height=720", pipeline_str)

    def test_run_sets_playing_on_start_and_null_on_stop(self):
        # A pre-set stop event makes _run() a single synchronous pass: PLAYING,
        # no bus message, then NULL, without a real thread or display.
        mgr = mod.VideoManager.__new__(mod.VideoManager)
        mgr.pipeline = MagicMock()
        mgr._stop_event = threading.Event()
        mgr._stop_event.set()
        fake_gst = MagicMock()
        with patch.object(mod, "Gst", fake_gst), \
             patch.object(mod.sys, "stdout", Stdout()):
            mgr._run()

        self.assertEqual(
            mgr.pipeline.set_state.call_args_list,
            [call(fake_gst.State.PLAYING), call(fake_gst.State.NULL)],
        )

    def test_run_stops_on_a_bus_error(self):
        mgr = mod.VideoManager.__new__(mod.VideoManager)
        mgr.pipeline = MagicMock()
        mgr._stop_event = threading.Event()
        fake_gst = MagicMock()
        msg = MagicMock()
        msg.type = fake_gst.MessageType.ERROR
        msg.parse_error.return_value = ("boom", "debug")
        bus = MagicMock()
        bus.timed_pop_filtered.return_value = msg
        mgr.pipeline.get_bus.return_value = bus
        with patch.object(mod, "Gst", fake_gst), \
             patch.object(mod.sys, "stdout", Stdout()):
            mgr._run()

        self.assertTrue(mgr._stop_event.is_set())
        self.assertEqual(
            mgr.pipeline.set_state.call_args_list[-1],
            call(fake_gst.State.NULL),
        )

    def test_stop_sends_eos_joins_the_thread_and_marks_stopped(self):
        mgr = mod.VideoManager.__new__(mod.VideoManager)
        mgr.enabled = True
        mgr.running = True
        mgr.pipeline = MagicMock()
        mgr.thread = MagicMock()
        mgr._stop_event = threading.Event()
        fake_gst = MagicMock()
        with patch.object(mod, "Gst", fake_gst), \
             patch.object(mod.sys, "stdout", Stdout()):
            mgr.stop()

        mgr.pipeline.send_event.assert_called_once_with(
            fake_gst.Event.new_eos.return_value
        )
        mgr.thread.join.assert_called_once_with(timeout=3.0)
        self.assertFalse(mgr.running)

    def test_stop_is_a_noop_when_never_started(self):
        mgr = mod.VideoManager(enabled=False)
        with patch.object(mod.sys, "stdout", Stdout()):
            mgr.stop()
        self.assertIsNone(mgr.pipeline)
        self.assertFalse(mgr.running)


class TestTick(unittest.TestCase):
    """tick() is the whole loop body: events, axes, HUD refresh, quit."""

    NEUTRAL_AXES = (0.0, 0.0, 0.0, 0.0, -1.0, -1.0)

    def _tick(self, events=(), axes=None, state=None, bench=False,
              link_state=mod.LINK_UP, video_mgr=None, hud_ctx=None):
        state = state if state is not None else mod.ControllerState()
        js = FakeJoystick(self.NEUTRAL_AXES if axes is None else axes)
        if video_mgr is None:
            video_mgr = MagicMock(enabled=False, running=False)
        out = Stdout()
        with patch.object(mod.sys, "stdout", out):
            keep_running = mod.tick(
                list(events), js, state, video_mgr,
                hud_ctx if hud_ctx is not None
                else _hud_ctx(_FakeSender(link_state), bench),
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

    def test_arm_button_clears_a_latched_estop(self):
        state = mod.ControllerState()
        state.estop = True
        _, state, _out = self._tick(
            [_event(mod.pygame.JOYBUTTONDOWN, button=7)], state=state
        )
        self.assertTrue(state.armed)
        self.assertFalse(state.estop)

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

    def test_video_overlay_replaces_the_terminal_when_running(self):
        state = mod.ControllerState()
        state.armed = True
        video_mgr = MagicMock(enabled=True, running=False)
        video_mgr.set_hud.return_value = True
        _, _state, out = self._tick(state=state, video_mgr=video_mgr)

        self.assertIn("ARMED", video_mgr.set_hud.call_args[0][0])
        self.assertIn("<span", video_mgr.set_hud.call_args[0][0])
        self.assertEqual(out.text(), "")

    def test_terminal_fallback_when_the_overlay_is_absent(self):
        state = mod.ControllerState()
        state.armed = True
        video_mgr = MagicMock(enabled=True, running=False)
        video_mgr.set_hud.return_value = False  # pipeline has no hud element
        _, _state, out = self._tick(state=state, video_mgr=video_mgr)
        self.assertIn("ARMED", out.text())

    def test_every_display_manager_receives_the_hud_markup(self):
        state = mod.ControllerState()
        state.armed = True
        first = MagicMock(enabled=True, running=False)
        second = MagicMock(enabled=True, running=False)
        first.set_hud.return_value = True
        second.set_hud.return_value = True
        _, _state, out = self._tick(state=state, video_mgr=[first, second])

        self.assertTrue(first.set_hud.called)
        self.assertTrue(second.set_hud.called)
        self.assertEqual(out.text(), "")

    def test_hud_refreshes_at_ten_hertz(self):
        state = mod.ControllerState()
        js = FakeJoystick(self.NEUTRAL_AXES)
        video_mgr = MagicMock(enabled=False, running=False)
        ctx = _hud_ctx(_FakeSender())
        out = Stdout()
        times = iter([100.0, 100.05, 100.2])
        with patch.object(mod.time, "monotonic", side_effect=lambda: next(times)), \
             patch.object(mod.sys, "stdout", out):
            for _ in range(3):
                mod.tick([], js, state, video_mgr, ctx)

        self.assertEqual(out.text().count("\033[2J"), 2)


class TestVideoSetHud(unittest.TestCase):
    """set_hud() writes Pango markup into the pipeline's named overlay."""

    def _manager(self, enabled=True, overlay=None):
        mgr = mod.VideoManager.__new__(mod.VideoManager)
        mgr.enabled = enabled
        mgr.pipeline = MagicMock()
        mgr.pipeline.get_by_name.return_value = overlay
        return mgr

    def test_pushes_markup_into_the_hud_element(self):
        overlay = MagicMock()
        mgr = self._manager(overlay=overlay)
        self.assertTrue(mgr.set_hud("<span>ARMED</span>"))
        mgr.pipeline.get_by_name.assert_called_once_with("hud")
        overlay.set_property.assert_called_once_with(
            "text", "<span>ARMED</span>"
        )

    def test_missing_overlay_returns_false(self):
        self.assertFalse(self._manager(overlay=None).set_hud("<span>x</span>"))

    def test_before_start_or_when_disabled_it_is_inert(self):
        mgr = mod.VideoManager()
        self.assertFalse(mgr.set_hud("<span>x</span>"))
        self.assertFalse(self._manager(enabled=False).set_hud("<span>x</span>"))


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

    def test_stops_every_stream_manager(self):
        state = MagicMock()
        sender = MagicMock()
        first, second = MagicMock(), MagicMock()
        with patch.object(mod.pygame, "quit"), \
             patch.object(mod.sys, "stdout", Stdout()), \
             patch.object(mod.sys, "exit", side_effect=SystemExit):
            with self.assertRaises(SystemExit):
                mod.shutdown(state, sender, [first, second])
        first.stop.assert_called_once_with()
        second.stop.assert_called_once_with()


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

    def test_fullscreen_flag(self):
        self.assertFalse(mod.parse_args([]).fullscreen)
        self.assertTrue(mod.parse_args(["--fullscreen"]).fullscreen)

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
        for flag in ("--host", "--port", "--no-video", "--fullscreen",
                     "--record", "--bench", "--calibrate", "--stream"):
            self.assertIn(flag, help_text)
        self.assertNotIn("--no-arm", help_text)

    def test_explicit_host_and_port(self):
        args = mod.parse_args(["--host", "10.0.0.7", "--port", "14551"])
        self.assertEqual(args.host, "10.0.0.7")
        self.assertEqual(args.port, 14551)

    def test_calibrate_flag(self):
        self.assertFalse(mod.parse_args([]).calibrate)
        self.assertTrue(mod.parse_args(["--calibrate"]).calibrate)


class TestVideoFlagInteractions(unittest.TestCase):
    """Section 4: --no-video wins over --record/--fullscreen and says so."""

    def _resolve(self, *argv):
        out = Stdout()
        with patch.object(mod.sys, "stdout", out):
            enabled, record_path, fullscreen = mod.resolve_video_options(
                mod.parse_args(list(argv))
            )
        return enabled, record_path, fullscreen, out.text()

    def test_defaults_run_video_without_recording_or_fullscreen(self):
        self.assertEqual(self._resolve(), (True, None, False, ""))

    def test_no_video_disables_the_window(self):
        self.assertEqual(self._resolve("--no-video"), (False, None, False, ""))

    def test_record_enables_video_and_sets_the_path(self):
        self.assertEqual(
            self._resolve("--record"), (True, mod.DEFAULT_RECORD_DIR, False, "")
        )

    def test_record_with_explicit_directory(self):
        self.assertEqual(
            self._resolve("--record", "/tmp/rec"), (True, "/tmp/rec", False, "")
        )

    def test_fullscreen_reaches_the_video_options(self):
        self.assertEqual(self._resolve("--fullscreen"), (True, None, True, ""))

    def test_no_video_with_record_is_ignored_with_a_warning(self):
        enabled, record_path, _fullscreen, output = self._resolve(
            "--no-video", "--record"
        )
        self.assertEqual((enabled, record_path), (False, None))
        self.assertIn("--record ignored", output)

    def test_no_video_with_fullscreen_makes_fullscreen_a_noop(self):
        enabled, _record_path, fullscreen, _output = self._resolve(
            "--no-video", "--fullscreen"
        )
        self.assertEqual((enabled, fullscreen), (False, False))

    def test_bench_does_not_change_video_options(self):
        self.assertEqual(self._resolve("--bench"), (True, None, False, ""))


class TestMainVideoWiring(unittest.TestCase):
    """main() resolves the CLI flags and hands them to VideoManager."""

    def _video_kwargs(self, *argv):
        fake_pygame = MagicMock()
        fake_pygame.joystick.get_count.return_value = 1
        fake_pygame.joystick.Joystick.return_value = _CalibrationPad([0.0], [])
        fake_video = MagicMock()
        fake_video.port = mod.FPV_PORT
        args = mod.parse_args(list(argv))
        with patch.object(mod, "parse_args", return_value=args), \
             patch.object(mod, "PYGAME_AVAILABLE", True), \
             patch.object(mod, "PYMAVLINK_AVAILABLE", True), \
             patch.object(mod, "pygame", fake_pygame), \
             patch.object(mod.signal, "signal"), \
             patch.object(mod, "VideoManager",
                          return_value=fake_video) as video_cls, \
             patch.object(mod, "MAVLinkSender"), \
             patch.object(mod, "tick", return_value=False), \
             patch.object(mod, "shutdown", side_effect=SystemExit), \
             patch.object(mod.sys, "stdout", Stdout()):
            with self.assertRaises(SystemExit):
                mod.main()
        return video_cls.call_args.kwargs

    def test_fullscreen_and_hud_reach_the_video_manager(self):
        kwargs = self._video_kwargs("--fullscreen", "--record", "/tmp/rec")
        self.assertTrue(kwargs["fullscreen"])
        self.assertTrue(kwargs["hud"])
        self.assertEqual(kwargs["record_path"], "/tmp/rec")

    def test_no_video_overrides_fullscreen(self):
        kwargs = self._video_kwargs("--no-video", "--fullscreen")
        self.assertFalse(kwargs["fullscreen"])
        self.assertFalse(kwargs["hud"])

    def test_one_manager_is_built_and_started_per_stream(self):
        fake_pygame = MagicMock()
        fake_pygame.joystick.get_count.return_value = 1
        fake_pygame.joystick.Joystick.return_value = _CalibrationPad([0.0], [])
        fake_video = MagicMock()
        fake_video.port = mod.FPV_PORT
        args = mod.parse_args(["--stream", "audio:5601:opus:audio"])
        with patch.object(mod, "parse_args", return_value=args), \
             patch.object(mod, "PYGAME_AVAILABLE", True), \
             patch.object(mod, "PYMAVLINK_AVAILABLE", True), \
             patch.object(mod, "pygame", fake_pygame), \
             patch.object(mod.signal, "signal"), \
             patch.object(mod, "VideoManager",
                          return_value=fake_video) as video_cls, \
             patch.object(mod, "MAVLinkSender"), \
             patch.object(mod, "tick", return_value=False), \
             patch.object(mod, "shutdown", side_effect=SystemExit), \
             patch.object(mod.sys, "stdout", Stdout()):
            with self.assertRaises(SystemExit):
                mod.main()

        specs = [call_args.args[0] for call_args in video_cls.call_args_list]
        self.assertEqual([spec.name for spec in specs], ["fpv", "audio"])
        self.assertEqual(fake_video.start.call_count, 2)


class TestCalibrateShortCircuit(unittest.TestCase):
    """--calibrate returns before sockets, threads or a video pipeline exist."""

    def test_calibrate_runs_before_any_other_setup(self):
        args = types.SimpleNamespace(calibrate=True)
        with patch.object(mod, "parse_args", return_value=args), \
             patch.object(mod, "run_calibration") as calibrate, \
             patch.object(mod.pygame, "init") as pygame_init:
            mod.main()

        calibrate.assert_called_once_with()
        pygame_init.assert_not_called()


class _CalibrationPad(FakeJoystick):
    """FakeJoystick plus the identity/button calls the calibration loop makes."""

    def __init__(self, axes, buttons=()):
        super().__init__(axes)
        self._buttons = list(buttons)

    def init(self):
        pass

    def get_name(self):
        return "Fake Pad"

    def get_numbuttons(self):
        return len(self._buttons)

    def get_button(self, index):
        return self._buttons[index]


class TestFormatCalibrationLine(unittest.TestCase):
    """The calibration readout is a pure function of axes and buttons."""

    def test_lists_every_axis_and_button(self):
        line = mod.format_calibration_line([0.0, 0.5], [0, 1])
        self.assertIn("[0]=+0.00", line)
        self.assertIn("[1]=+0.50", line)
        self.assertIn("Axes:", line)
        self.assertIn("Btns:", line)

    def test_active_axis_is_highlighted(self):
        line = mod.format_calibration_line([0.0, 0.5], [])
        self.assertIn(mod.YELLOW + "[1]=+0.50" + mod.RESET, line)
        self.assertIn(mod.GREY + "[0]=+0.00" + mod.RESET, line)

    def test_pressed_button_is_highlighted(self):
        line = mod.format_calibration_line([], [0, 1])
        self.assertIn(mod.GREEN + "[1]" + mod.RESET, line)
        self.assertIn(mod.GREY + "[0]" + mod.RESET, line)

    def test_empty_pad_does_not_raise(self):
        line = mod.format_calibration_line([], [])
        self.assertIn("Axes:", line)
        self.assertIn("Btns:", line)


class TestRunCalibration(unittest.TestCase):
    """run_calibration() with a fake pygame module exits on Ctrl+C."""

    def _run(self, pad):
        fake_pygame = MagicMock()
        fake_pygame.joystick.get_count.return_value = 1
        fake_pygame.joystick.Joystick.return_value = pad
        out = Stdout()
        with patch.object(mod, "PYGAME_AVAILABLE", True), \
             patch.object(mod, "pygame", fake_pygame), \
             patch.object(mod.time, "sleep", side_effect=KeyboardInterrupt), \
             patch.object(mod.sys, "stdout", out):
            mod.run_calibration()
        return out.text(), fake_pygame

    def test_prints_axes_and_buttons_then_exits_on_ctrl_c(self):
        text, fake_pygame = self._run(_CalibrationPad([0.0, 0.5], [0, 1]))
        self.assertIn("Calibrating: Fake Pad", text)
        self.assertIn("Axes: 2", text)
        self.assertIn("Buttons: 2", text)
        self.assertIn("[1]=+0.50", text)
        self.assertIn("Calibration done", text)
        fake_pygame.quit.assert_called_once()

    def test_no_gamepad_exits_before_the_loop(self):
        fake_pygame = MagicMock()
        fake_pygame.joystick.get_count.return_value = 0
        out = Stdout()
        with patch.object(mod, "PYGAME_AVAILABLE", True), \
             patch.object(mod, "pygame", fake_pygame), \
             patch.object(mod.time, "sleep") as sleep, \
             patch.object(mod.sys, "stdout", out):
            mod.run_calibration()
        self.assertIn("No gamepad found", out.text())
        sleep.assert_not_called()

    def test_missing_pygame_reports_and_returns(self):
        out = Stdout()
        with patch.object(mod, "PYGAME_AVAILABLE", False), \
             patch.object(mod.sys, "stdout", out):
            mod.run_calibration()
        self.assertIn("pygame is not available", out.text())


if __name__ == "__main__":
    unittest.main()
