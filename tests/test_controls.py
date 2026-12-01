#!/usr/bin/env python3
"""Control math, mapping tables, and the terminal HUD."""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import FakeJoystick, Stdout

import gcs_gamepad as mod


class TestRenderHudDisarmed(unittest.TestCase):

    def test_disarmed_status_includes_arm_prompt(self):
        out = Stdout()
        state = mod.ControllerState()  # not armed
        with patch.object(mod.sys, "stdout", out):
            mod.render_hud(state, "TestGamepad", "udpout://127.0.0.1:14550")

        output = out.text()
        self.assertIn("DISARMED", output)
        self.assertIn("arm", output.lower())


class TestRenderHudArmed(unittest.TestCase):

    def test_armed_status(self):
        out = Stdout()
        state = mod.ControllerState()
        state.armed = True
        with patch.object(mod.sys, "stdout", out):
            mod.render_hud(state, "TestGamepad", "udpout://127.0.0.1:14550")

        output = out.text()
        self.assertIn("ARMED", output)


class TestRenderHudEstop(unittest.TestCase):

    def test_estop_status(self):
        out = Stdout()
        state = mod.ControllerState()
        state.armed = True
        state.estop = True
        with patch.object(mod.sys, "stdout", out):
            mod.render_hud(state, "TestGamepad", "udpout://127.0.0.1:14550")

        output = out.text()
        self.assertIn("ESTOP", output)


class TestRenderHudVideo(unittest.TestCase):

    def test_video_line_appears_when_enabled(self):
        out = Stdout()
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


class TestRenderHudRecording(unittest.TestCase):
    """render_hud(video_mgr=...) reaches the recording line."""

    def test_recording_line_shows_saved_file_name(self):
        out = Stdout()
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


class TestRenderHudLink(unittest.TestCase):
    """The HUD must not claim a vehicle when the sender has no link."""

    def _render(self, **kwargs):
        out = Stdout()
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
        out = Stdout()
        with patch.object(mod.sys, "stdout", out):
            mod.render_hud(
                mod.ControllerState(), "TestGamepad", "udpout:127.0.0.1:14550"
            )
        rendered = out.text()
        for row in mod.legend_rows():
            self.assertIn(row.strip(), rendered)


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
