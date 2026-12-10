#!/usr/bin/env python3
"""Control math, mapping tables, and the terminal HUD."""

import os
import sys
import threading
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import FakeJoystick

import gcs_gamepad as mod


def _hud_ctx(bench=False, video_port=5600):
    """The subset of hud_ctx that hud_rows() reads."""
    return {
        "js_name":    "TestGamepad",
        "conn_str":   "udpout:127.0.0.1:14550",
        "bench":      bench,
        "video_port": video_port,
    }


def _rows(state=None, *, link=mod.LINK_DOWN, rec=None, bench=False,
          video_port=5600):
    state = state if state is not None else mod.ControllerState()
    return mod.hud_rows(state, _hud_ctx(bench, video_port), link, rec)


def _text(rows):
    return "\n".join(text for text, _style in rows)


class TestHudRows(unittest.TestCase):
    """hud_rows() is the single source of HUD content for both renderers."""

    def test_disarmed_status_prompts_for_the_arm_button(self):
        index, label, _action = mod.BUTTONS["arm"]
        rows = _rows()
        status = rows[0][0]
        self.assertIn("DISARMED", status)
        self.assertIn(label, status)
        self.assertIn(f"button {index}", status)
        self.assertEqual(rows[0][1], "warn")

    def test_armed_status(self):
        state = mod.ControllerState()
        state.armed = True
        rows = _rows(state)
        self.assertIn("ARMED", rows[0][0])
        self.assertNotIn("DISARMED", rows[0][0])
        self.assertEqual(rows[0][1], "ok")

    def test_bench_status_names_the_flag(self):
        state = mod.ControllerState()
        state.armed = True
        self.assertIn("--bench", _rows(state, bench=True)[0][0])

    def test_estop_status_wins_over_armed(self):
        state = mod.ControllerState()
        state.armed = True
        state.estop = True
        rows = _rows(state)
        self.assertIn("ESTOP", rows[0][0])
        self.assertEqual(rows[0][1], "error")

    def test_channel_rows_show_microsecond_values_and_bars(self):
        state = mod.ControllerState()
        state.steering_mav = 2000
        state.throttle_mav = 1100
        text = _text(_rows(state))
        self.assertIn("Steering", text)
        self.assertIn("2000µs", text)
        self.assertIn("Throttle", text)
        self.assertIn("1100µs", text)
        self.assertIn(mod.mav_bar(2000), text)

    def test_link_state_is_reported(self):
        self.assertIn("link up", _text(_rows(link=mod.LINK_UP)))
        self.assertIn("link DOWN", _text(_rows(link=mod.LINK_DOWN)))

    def test_video_port_is_reported(self):
        self.assertIn("video 5600", _text(_rows(video_port=5600)))
        self.assertIn("video off", _text(_rows(video_port=None)))

    def test_recording_line_only_when_recording(self):
        self.assertNotIn("REC", _text(_rows(rec=None)))
        recording = _text(_rows(rec="REC 12:00:00 flight.mkv"))
        self.assertIn("REC 12:00:00 flight.mkv", recording)

    def test_legend_is_shown_while_disarmed(self):
        text = _text(_rows())
        for row in mod.legend_rows():
            self.assertIn(row, text)

    def test_legend_is_hidden_while_armed(self):
        state = mod.ControllerState()
        state.armed = True
        text = _text(_rows(state))
        for row in mod.legend_rows():
            self.assertNotIn(row, text)


class TestRenderAnsi(unittest.TestCase):
    """The terminal renderer clears, homes, then draws the rows in colour."""

    def test_clears_and_redraws_from_home(self):
        out = mod.render_ansi([("hello", "muted")])
        self.assertTrue(out.startswith("\033[2J\033[H"))
        self.assertIn("hello", out)
        self.assertTrue(out.endswith("\n"))

    def test_styles_emit_ansi_colours(self):
        out = mod.render_ansi([("armed", "ok"), ("stopped", "error")])
        self.assertIn(mod.GREEN + mod.BOLD + "armed" + mod.RESET, out)
        self.assertIn(mod.RED + mod.BOLD + "stopped" + mod.RESET, out)

    def test_unknown_style_is_plain_text(self):
        out = mod.render_ansi([("plain", "mystery")])
        self.assertIn("plain", out)
        self.assertNotIn("\033[3", out)

    def test_renders_the_same_rows_as_pango(self):
        rows = _rows()
        ansi = mod.render_ansi(rows)
        pango = mod.render_pango(rows)
        for text, _style in rows:
            self.assertIn(text, ansi)
            self.assertIn(text.replace("&", "&amp;"), pango)


class TestRenderPango(unittest.TestCase):
    """Pango markup for textoverlay; every interpolated value is escaped."""

    def test_escapes_markup_characters(self):
        out = mod.render_pango([("a < b & c > d", "muted")])
        self.assertIn("&lt;", out)
        self.assertIn("&amp;", out)
        self.assertIn("&gt;", out)
        self.assertNotIn("< b", out)

    def test_status_line_uses_the_large_span(self):
        state = mod.ControllerState()
        state.armed = True
        self.assertIn('size="x-large"', mod.render_pango(_rows(state)))

    def test_rows_are_separated_by_newlines(self):
        out = mod.render_pango([("one", "muted"), ("two", "muted")])
        self.assertEqual(out.count("\n"), 1)
        self.assertLess(out.index("one"), out.index("two"))

    def test_plain_style_has_no_span(self):
        self.assertEqual(mod.render_pango([("plain", "mystery")]), "plain")


class TestRecordingLabel(unittest.TestCase):
    """The recording label is only present when a file is being written."""

    def _manager(self, **kwargs):
        mgr = MagicMock(spec=mod.VideoManager)
        mgr.enabled = kwargs.get("enabled", True)
        mgr.running = kwargs.get("running", True)
        mgr.output_file_str = kwargs.get("path", "/tmp/rec/flight.mkv")
        return mgr

    def test_no_label_without_video(self):
        self.assertIsNone(mod.recording_label(self._manager(enabled=False)))

    def test_no_label_without_a_file(self):
        self.assertIsNone(mod.recording_label(self._manager(path="")))

    def test_live_recording_names_the_file(self):
        label = mod.recording_label(self._manager())
        self.assertIn("REC", label)
        self.assertIn("flight.mkv", label)

    def test_saved_recording_is_marked(self):
        label = mod.recording_label(self._manager(running=False))
        self.assertIn("[SAVED]", label)
        self.assertIn("flight.mkv", label)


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


class TestAxisGuards(unittest.TestCase):
    """A pad with fewer axes must not raise, and missing axes read neutral."""

    def test_axis_or_reads_present_axis(self):
        js = FakeJoystick([0.5, 0.0, 0.0, 0.0, 0.75])
        self.assertEqual(mod.axis_or(js, 4, -1.0), 0.75)

    def test_axis_or_returns_default_when_axis_missing(self):
        js = FakeJoystick([0.0, 0.0, 0.0, 0.0])
        self.assertEqual(mod.axis_or(js, 4, -1.0), -1.0)

    def test_four_axis_pad_is_neutral_and_does_not_raise(self):
        js = FakeJoystick([0.0, 0.0, 0.0, 0.0])
        steer, thr, active = mod.read_controls(js)
        self.assertEqual((steer, thr), (mod.MAV_CENTRE, mod.MAV_CENTRE))
        self.assertFalse(active)

    def test_five_axis_pad_ignores_missing_reverse_trigger(self):
        js = FakeJoystick([0.0, 0.0, 0.0, 0.0, -1.0])
        self.assertEqual(mod.read_controls(js)[1], mod.MAV_CENTRE)

    def test_full_pad_still_drives_both_channels(self):
        js = FakeJoystick([1.0, 0.0, 0.0, 0.0, 1.0, -1.0])
        steer, thr, active = mod.read_controls(js)
        self.assertEqual(steer, mod.MAV_MAX)
        self.assertGreater(thr, mod.MAV_CENTRE)
        self.assertTrue(active)


class TestControllerState(unittest.TestCase):
    """ControllerState is shared by three threads and a signal handler."""

    def test_safe_neutral_reenters_from_a_signal_handler(self):
        # SIGINT lands on the main thread, which can already hold the lock
        # inside tick() or hud_rows(). shutdown() then calls safe_neutral()
        # on the same thread: a plain Lock would deadlock the shutdown.
        state = mod.ControllerState()
        state.steering_mav = 2000
        with state.lock:
            self.assertTrue(state.lock.acquire(timeout=0.1))
            try:
                state.safe_neutral()
                self.assertEqual(state.steering_mav, mod.MAV_CENTRE)
            finally:
                state.lock.release()

    def test_lock_excludes_other_threads(self):
        # Reentrancy must stay thread-local: the sender thread must still
        # block while the main thread holds the lock.
        state = mod.ControllerState()
        blocked = threading.Thread(target=state.safe_neutral, daemon=True)
        with state.lock:
            blocked.start()
            blocked.join(timeout=0.2)
            self.assertTrue(blocked.is_alive())
        blocked.join(timeout=2.0)
        self.assertFalse(blocked.is_alive())
        self.assertEqual(state.steering_mav, mod.MAV_CENTRE)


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


class TestTriggerRangeCheck(unittest.TestCase):
    """A driver reporting 0..1 turns "released" into half throttle."""

    def test_standard_minus_one_to_one_pad_is_silent(self):
        js = FakeJoystick([0.0, 0.0, 0.0, 0.0, -1.0, -1.0])
        self.assertEqual(mod.trigger_range_warnings(js), [])

    def test_zero_to_one_driver_is_warned_for_both_triggers(self):
        js = FakeJoystick([0.0, 0.0, 0.0, 0.0, 0.0, 0.0])
        warnings = mod.trigger_range_warnings(js)
        self.assertEqual(len(warnings), 2)
        for warning in warnings:
            self.assertIn("calibrate", warning.lower())

    def test_single_bad_trigger_is_named(self):
        js = FakeJoystick([0.0, 0.0, 0.0, 0.0, 0.0, -1.0])
        warnings = mod.trigger_range_warnings(js)
        self.assertEqual(len(warnings), 1)
        self.assertIn("forward", warnings[0])

    def test_rest_at_the_threshold_is_not_warned(self):
        # raw -0.4 normalises to exactly 0.3; the check is strictly greater.
        js = FakeJoystick([0.0, 0.0, 0.0, 0.0, -0.4, -1.0])
        self.assertEqual(mod.trigger_range_warnings(js), [])

    def test_missing_trigger_axes_are_silent(self):
        js = FakeJoystick([0.0, 0.0, 0.0, 0.0])
        self.assertEqual(mod.trigger_range_warnings(js), [])


class TestDeadzone(unittest.TestCase):
    """Stick drift inside the deadzone is dropped; the rest is rescaled."""

    def test_inside_deadzone_is_exactly_zero(self):
        for value in (-0.079, -0.04, 0.0, 0.04, 0.079):
            with self.subTest(value=value):
                self.assertEqual(
                    mod.apply_deadzone(value, mod.STICK_DEADZONE), 0.0
                )

    def test_deadzone_boundary_is_zero(self):
        self.assertEqual(mod.apply_deadzone(0.08, 0.08), 0.0)
        self.assertEqual(mod.apply_deadzone(-0.08, 0.08), 0.0)

    def test_sign_is_preserved(self):
        self.assertGreater(mod.apply_deadzone(0.5, 0.08), 0.0)
        self.assertLess(mod.apply_deadzone(-0.5, 0.08), 0.0)

    def test_full_scale_is_a_fixed_point(self):
        self.assertAlmostEqual(mod.apply_deadzone(1.0, 0.08), 1.0)
        self.assertAlmostEqual(mod.apply_deadzone(-1.0, 0.08), -1.0)

    def test_remaining_range_is_rescaled_to_full_travel(self):
        # (0.54 - 0.08) / (1 - 0.08) == 0.5: output spans the whole 0..1 range.
        self.assertAlmostEqual(mod.apply_deadzone(0.54, 0.08), 0.5)
        self.assertAlmostEqual(mod.apply_deadzone(-0.54, 0.08), -0.5)

    def test_output_is_monotonic(self):
        values = [-1.0, -0.6, -0.08, 0.0, 0.08, 0.6, 1.0]
        out = [mod.apply_deadzone(value, 0.08) for value in values]
        self.assertEqual(out, sorted(out))

    def test_shipped_deadzone_is_008(self):
        # 0.08 is the documented deadzone: 0.07 is drift, 0.09 is intent.
        self.assertEqual(mod.apply_deadzone(0.07, mod.STICK_DEADZONE), 0.0)
        self.assertGreater(mod.apply_deadzone(0.09, mod.STICK_DEADZONE), 0.0)


class TestExpo(unittest.TestCase):
    """expo blends linear and cubic: 0 linear, 1 cubic, 0.5 the design curve."""

    def test_expo_zero_is_identity(self):
        for value in (-1.0, -0.5, 0.0, 0.25, 1.0):
            with self.subTest(value=value):
                self.assertEqual(mod.apply_expo(value, 0.0), value)

    def test_expo_one_is_cubic(self):
        for value in (-1.0, -0.5, 0.5, 1.0):
            with self.subTest(value=value):
                self.assertAlmostEqual(mod.apply_expo(value, 1.0), value ** 3)

    def test_zero_and_full_scale_are_fixed_points(self):
        for expo in (0.0, 0.5, 1.0):
            with self.subTest(expo=expo):
                self.assertEqual(mod.apply_expo(0.0, expo), 0.0)
                self.assertAlmostEqual(mod.apply_expo(1.0, expo), 1.0)
                self.assertAlmostEqual(mod.apply_expo(-1.0, expo), -1.0)

    def test_half_stick_is_31_percent_at_the_design_expo(self):
        # design.md section 6: at half stick the demand is 31% of travel.
        self.assertAlmostEqual(mod.apply_expo(0.5, mod.STEERING_EXPO), 0.3125)

    def test_curve_is_monotonic(self):
        values = [-1.0 + i * 0.05 for i in range(41)]
        out = [mod.apply_expo(value, mod.STEERING_EXPO) for value in values]
        for lower, higher in zip(out, out[1:]):
            self.assertLess(lower, higher)

    def test_curve_is_odd(self):
        for value in (0.1, 0.5, 0.9):
            with self.subTest(value=value):
                self.assertAlmostEqual(
                    mod.apply_expo(-value, mod.STEERING_EXPO),
                    -mod.apply_expo(value, mod.STEERING_EXPO),
                )


class TestAxisToMav(unittest.TestCase):
    """axis_to_mav pins 1500 neutral, 1000/2000 full lock, and the clamps."""

    def test_centre_is_exactly_neutral(self):
        self.assertEqual(mod.axis_to_mav(0.0), mod.MAV_CENTRE)
        self.assertEqual(
            mod.axis_to_mav(0.0, expo=mod.STEERING_EXPO), mod.MAV_CENTRE
        )

    def test_inside_deadzone_is_exactly_neutral(self):
        for value in (-0.079, -0.04, 0.04, 0.079):
            with self.subTest(value=value):
                self.assertEqual(
                    mod.axis_to_mav(value, expo=mod.STEERING_EXPO),
                    mod.MAV_CENTRE,
                )

    def test_full_lock_reaches_the_endpoints(self):
        self.assertEqual(mod.axis_to_mav(1.0), mod.MAV_MAX)
        self.assertEqual(mod.axis_to_mav(-1.0), mod.MAV_MIN)

    def test_out_of_range_input_is_clamped(self):
        self.assertEqual(mod.axis_to_mav(1.5), mod.MAV_MAX)
        self.assertEqual(mod.axis_to_mav(-1.5), mod.MAV_MIN)
        self.assertEqual(mod.axis_to_mav(3.0), mod.MAV_MAX)
        self.assertEqual(mod.axis_to_mav(-3.0), mod.MAV_MIN)

    def test_invert_flips_the_ends(self):
        self.assertEqual(mod.axis_to_mav(1.0, invert=True), mod.MAV_MIN)
        self.assertEqual(mod.axis_to_mav(-1.0, invert=True), mod.MAV_MAX)

    def test_expo_shapes_the_midpoint_downward(self):
        linear = mod.axis_to_mav(0.5, deadzone=0.0, expo=0.0)
        cubic = mod.axis_to_mav(0.5, deadzone=0.0, expo=1.0)
        self.assertEqual(linear, 1750)
        self.assertEqual(cubic, 1562)
        self.assertLess(cubic, linear)

    def test_design_curve_is_symmetric_within_one_count(self):
        right = mod.axis_to_mav(0.5, expo=mod.STEERING_EXPO) - mod.MAV_CENTRE
        left = mod.MAV_CENTRE - mod.axis_to_mav(-0.5, expo=mod.STEERING_EXPO)
        self.assertGreater(right, 0)
        # int() truncates toward zero, so the sides can differ by one count.
        self.assertAlmostEqual(left, right, delta=1)

    def test_default_deadzone_is_the_shipped_deadzone(self):
        # axis_to_mav's default deadzone must track STICK_DEADZONE.
        self.assertEqual(mod.axis_to_mav(0.07, expo=mod.STEERING_EXPO),
                         mod.MAV_CENTRE)
        self.assertGreater(mod.axis_to_mav(0.09, expo=mod.STEERING_EXPO),
                           mod.MAV_CENTRE)

    def test_missing_steer_axis_reads_neutral(self):
        # A pad with fewer axes than AXES["steer"] still produces 1500/1500.
        self.assertEqual(
            mod.read_controls(FakeJoystick([])),
            (mod.MAV_CENTRE, mod.MAV_CENTRE, False),
        )


class TestTriggerToMav(unittest.TestCase):
    """Forward drives 1500..2000, reverse 1000..1500, both together neutral."""

    def test_released_triggers_are_neutral(self):
        self.assertEqual(mod.trigger_to_mav(0.0, 0.0), mod.MAV_CENTRE)

    def test_forward_only_reaches_full(self):
        self.assertEqual(mod.trigger_to_mav(1.0, 0.0), mod.MAV_MAX)

    def test_reverse_only_reaches_full(self):
        self.assertEqual(mod.trigger_to_mav(0.0, 1.0), mod.MAV_MIN)

    def test_both_triggers_together_are_neutral(self):
        self.assertEqual(mod.trigger_to_mav(1.0, 1.0), mod.MAV_CENTRE)
        self.assertEqual(
            mod.trigger_to_mav(0.8, 0.8, expo=mod.THROTTLE_EXPO),
            mod.MAV_CENTRE,
        )

    def test_partial_trigger_moves_off_neutral(self):
        self.assertGreater(mod.trigger_to_mav(0.25, 0.0), mod.MAV_CENTRE)
        self.assertLess(mod.trigger_to_mav(0.0, 0.25), mod.MAV_CENTRE)

    def test_expo_shrinks_partial_travel(self):
        linear = mod.trigger_to_mav(0.5, 0.0, expo=0.0)
        shaped = mod.trigger_to_mav(0.5, 0.0, expo=mod.THROTTLE_EXPO)
        self.assertEqual(linear, 1750)
        self.assertEqual(shaped, 1656)
        self.assertLess(shaped, linear)

    def test_reverse_curve_mirrors_forward_within_one_count(self):
        forward = mod.trigger_to_mav(0.5, 0.0, expo=mod.THROTTLE_EXPO)
        reverse = mod.trigger_to_mav(0.0, 0.5, expo=mod.THROTTLE_EXPO)
        self.assertAlmostEqual(
            forward - mod.MAV_CENTRE, mod.MAV_CENTRE - reverse, delta=1
        )

    def test_inputs_outside_zero_to_one_are_clamped(self):
        self.assertEqual(mod.trigger_to_mav(1.5, 0.0), mod.MAV_MAX)
        self.assertEqual(mod.trigger_to_mav(0.0, 1.5), mod.MAV_MIN)

    def test_negative_normalised_input_counts_as_released(self):
        self.assertEqual(mod.trigger_to_mav(-0.5, 0.0), mod.MAV_CENTRE)
        self.assertEqual(mod.trigger_to_mav(0.0, -0.5), mod.MAV_CENTRE)

    def test_read_controls_normalises_then_shapes_the_trigger(self):
        # Raw 0.0 normalises to 0.5, then expo 0.5 shapes it.
        forward = mod.read_controls(FakeJoystick([0, 0, 0, 0, 0.0, -1.0]))[1]
        reverse = mod.read_controls(FakeJoystick([0, 0, 0, 0, -1.0, 0.0]))[1]
        self.assertEqual(forward, 1656)
        self.assertEqual(reverse, 1343)


class TestMavBar(unittest.TestCase):
    """mav_bar brackets the value and fills in proportion."""

    def test_centre_and_full(self):
        centre = mod.mav_bar(1500)
        full = mod.mav_bar(2000)
        self.assertTrue(centre.startswith("["))
        self.assertTrue(centre.endswith("]"))
        self.assertNotIn("░", full)
        self.assertIn("█", full)


if __name__ == "__main__":
    unittest.main()
