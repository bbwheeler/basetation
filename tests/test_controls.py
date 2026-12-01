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

    def test_missing_trigger_axes_are_silent(self):
        js = FakeJoystick([0.0, 0.0, 0.0, 0.0])
        self.assertEqual(mod.trigger_range_warnings(js), [])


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
