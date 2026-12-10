#!/usr/bin/env python3
"""MAVLinkSender: connect, cadence, failsafes, stop ordering."""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from support import FakeClock, FakeMav, Stdout

import gcs_gamepad as mod


def _connected_sender(armed=True, bench=False, last_input=100.0,
                      steer=1900, throttle=1700):
    """A sender with a fake socket attached, no thread, monotonic deadline 0."""
    state = mod.ControllerState()
    state.armed = armed
    state.steering_mav = steer
    state.throttle_mav = throttle
    state.last_input_ts = last_input
    sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", state, bench=bench)
    fake = FakeMav()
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
             patch.object(mod.sys, "stdout", Stdout()):
            self.assertFalse(sender.connect())

        self.assertEqual(sender.link_state, mod.LINK_DOWN)
        self.assertIsNone(sender.mav)

    def test_connect_success_sets_link_up(self):
        fake = FakeMav()
        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        with patch.object(mod, "PYMAVLINK_AVAILABLE", True), \
             patch.object(mod.mavutil, "mavlink_connection", return_value=fake), \
             patch.object(mod.sys, "stdout", Stdout()):
            self.assertTrue(sender.connect())

        self.assertIs(sender.mav, fake)
        self.assertEqual(sender.link_state, mod.LINK_UP)

    def test_tick_retries_connect_once_per_retry_interval(self):
        attempts = []

        def flaky(conn_str, **kwargs):
            attempts.append(conn_str)
            if len(attempts) < 3:
                raise OSError("network unreachable")
            return FakeMav()

        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        with patch.object(mod, "PYMAVLINK_AVAILABLE", True), \
             patch.object(mod.mavutil, "mavlink_connection", side_effect=flaky), \
             patch.object(mod.sys, "stdout", Stdout()):
            for t in (100.0, 100.5, 101.0, 101.5, 102.0):
                sender.tick(t)   # must never raise

        # Attempts at 100.0, 101.0, 102.0 — not on every 64 Hz tick.
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sender.link_state, mod.LINK_UP)
        self.assertIsInstance(sender.mav, FakeMav)

    def test_no_socket_sends_nothing(self):
        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        sender._next_connect = float("inf")   # suppress the retry for this test
        with patch.object(mod.sys, "stdout", Stdout()):
            sender.tick(1.0)
        self.assertIsNone(sender.mav)
        self.assertEqual(sender.link_state, mod.LINK_DOWN)

    def test_connect_without_pymavlink_reports_down(self):
        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        out = Stdout()
        with patch.object(mod, "PYMAVLINK_AVAILABLE", False), \
             patch.object(mod.sys, "stdout", out):
            self.assertFalse(sender.connect())
        self.assertIsNone(sender.mav)
        self.assertEqual(sender.link_state, mod.LINK_DOWN)
        self.assertIn("MAVLink unavailable", out.text())

    def test_run_loop_retries_connect_until_it_succeeds(self):
        attempts = []

        def flaky(conn_str, **kwargs):
            attempts.append(conn_str)
            if len(attempts) < 3:
                raise OSError("network unreachable")
            return FakeMav()

        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        clock = FakeClock(100.0)

        def wait(delay):
            clock.advance(delay)
            if clock.now >= 102.1:
                sender._stop_event.set()

        with patch.object(mod, "PYMAVLINK_AVAILABLE", True), \
             patch.object(mod.mavutil, "mavlink_connection", side_effect=flaky), \
             patch.object(mod.sys, "stdout", Stdout()), \
             patch.object(mod.time, "monotonic", clock), \
             patch.object(sender._stop_event, "wait", side_effect=wait):
            sender.run()   # a failed connect must not end the thread

        self.assertEqual(len(attempts), 3)   # 100.0, 101.0, 102.0
        self.assertEqual(sender.link_state, mod.LINK_UP)
        self.assertIsInstance(sender.mav, FakeMav)
        self.assertGreater(len(sender.mav.rc), 0)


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

    def test_one_heartbeat_per_second_over_five_seconds(self):
        # last_input far in the future: the watchdog never fires, so only
        # heartbeat timing is under test.
        sender, _state, fake = _connected_sender(last_input=1e9)
        for i in range(64 * 5):
            sender.tick(100.0 + i * mod.RC_SEND_INTERVAL)
        beats = [e for e in fake.events if e[0] == "heartbeat"]
        self.assertEqual(len(beats), 5)

    def test_disarmed_sends_neutral_on_every_tick(self):
        sender, _state, fake = _connected_sender(armed=False, steer=2000,
                                                 throttle=1000)
        for i in range(8):
            sender.tick(100.0 + i * mod.RC_SEND_INTERVAL)
        self.assertEqual(fake.rc, [(mod.MAV_CENTRE, mod.MAV_CENTRE)] * 8)

    def test_disarmed_is_neutral(self):
        sender, _state, fake = _connected_sender(armed=False)
        sender.tick(100.0)
        self.assertEqual(fake.rc[-1], (mod.MAV_CENTRE, mod.MAV_CENTRE))

    def test_estop_is_neutral_even_when_armed(self):
        sender, state, fake = _connected_sender(armed=True)
        state.estop = True
        sender.tick(100.0)
        self.assertEqual(fake.rc[-1], (mod.MAV_CENTRE, mod.MAV_CENTRE))

    def test_estop_latches_neutral_across_ticks(self):
        sender, state, fake = _connected_sender(armed=True, bench=True)
        state.estop = True
        for i in range(8):
            sender.tick(100.0 + i * mod.RC_SEND_INTERVAL)
        self.assertEqual(fake.rc, [(mod.MAV_CENTRE, mod.MAV_CENTRE)] * 8)

    def test_bench_does_not_bypass_the_arm_gate(self):
        sender, _state, fake = _connected_sender(armed=False, bench=True)
        sender.tick(100.0)
        self.assertEqual(fake.rc[-1], (mod.MAV_CENTRE, mod.MAV_CENTRE))

    def test_armed_with_fresh_input_sends_live_sticks(self):
        sender, _state, fake = _connected_sender()
        sender.tick(100.4)
        self.assertEqual(fake.rc[-1], (1900, 1700))

    def test_watchdog_window_restarts_with_fresh_input(self):
        sender, state, fake = _connected_sender(last_input=100.0)
        for offset in (0.4, 0.8):
            state.last_input_ts = 100.0 + offset   # the main loop saw input
            sender.tick(100.0 + offset)
            self.assertEqual(fake.rc[-1], (1900, 1700))
        sender.tick(100.8 + mod.RC_TIMEOUT + 0.01)
        self.assertEqual(fake.rc[-1], (mod.MAV_CENTRE, mod.MAV_CENTRE))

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
        with patch.object(mod.sys, "stdout", Stdout()):
            sender.tick(100.0)
        self.assertEqual(sender.link_state, mod.LINK_DOWN)
        with patch.object(mod.sys, "stdout", Stdout()):
            sender.tick(100.1)
        self.assertEqual(sender.link_state, mod.LINK_UP)

    def test_sender_keeps_transmitting_after_a_failed_send(self):
        sender, _state, fake = _connected_sender()
        fake.fail_rc = 1
        with patch.object(mod.sys, "stdout", Stdout()):
            sender.tick(100.0)
        self.assertEqual(fake.rc, [])
        with patch.object(mod.sys, "stdout", Stdout()):
            sender.tick(100.1)
        self.assertEqual(fake.rc, [(1900, 1700)])

    def test_repeated_failure_logs_once(self):
        sender, _state, fake = _connected_sender()
        fake.fail_rc = 3
        out = Stdout()
        with patch.object(mod.sys, "stdout", out):
            sender.tick(100.0)
            sender.tick(100.1)
            sender.tick(100.2)
        self.assertEqual(out.text().count("link down"), 1)


class TestMessageEncoding(unittest.TestCase):
    """The MAVLink fields robocontrol relies on (section 6 contract)."""

    def test_rc_override_broadcasts_and_zeroes_unused_channels(self):
        sender, _state, _fake = _connected_sender(steer=1900, throttle=1700)
        mav = MagicMock()
        sender.mav = mav
        sender.tick(100.0)

        args = mav.mav.rc_channels_override_send.call_args.args
        self.assertEqual(args, (0, 0, 1900, 0, 1700, 0, 0, 0, 0, 0))
        mav.mav.heartbeat_send.assert_called_once()


class TestSenderStop(unittest.TestCase):
    """stop() joins the loop, then sends neutral last, then closes."""

    def test_stop_joins_before_the_final_neutral(self):
        sender, _state, fake = _connected_sender()
        sender.tick(100.0)
        self.assertIn(("rc", 1900, 1700), fake.events)

        sender.is_alive = lambda: True
        sender.join = lambda timeout=None: fake.events.append(("join",))
        with patch.object(mod.sys, "stdout", Stdout()):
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
        with patch.object(mod.sys, "stdout", Stdout()):
            sender.stop()
        self.assertTrue(sender._stop_event.is_set())
        self.assertEqual(sender.link_state, mod.LINK_DOWN)

    def test_stop_twice_sends_one_neutral_and_one_close(self):
        sender, _state, fake = _connected_sender()
        sender.is_alive = lambda: False
        with patch.object(mod.sys, "stdout", Stdout()):
            sender.stop()
            sender.stop()   # second stop must not re-send or raise

        self.assertEqual(fake.rc, [(mod.MAV_CENTRE, mod.MAV_CENTRE)])
        self.assertEqual(fake.events.count(("close",)), 1)

    def test_stop_survives_a_failing_final_neutral(self):
        sender, _state, fake = _connected_sender()
        fake.fail_rc = 1
        sender.is_alive = lambda: False
        with patch.object(mod.sys, "stdout", Stdout()):
            sender.stop()   # must not raise

        self.assertIn(("close",), fake.events)
        self.assertIsNone(sender.mav)
        self.assertEqual(sender.link_state, mod.LINK_DOWN)


class TestSenderRunLoop(unittest.TestCase):
    """run() drives tick() on a monotonic deadline and stops on the event."""

    def test_run_ticks_and_waits_until_stopped(self):
        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        clock = FakeClock(1000.0)
        ticks = []

        def fake_tick(now):
            ticks.append(now)
            if len(ticks) == 3:
                sender._stop_event.set()

        sender.tick = fake_tick
        waits = []

        def wait(delay):
            waits.append(delay)
            clock.advance(delay)    # a real wait blocks for `delay`

        with patch.object(mod.time, "monotonic", clock), \
             patch.object(sender._stop_event, "wait", side_effect=wait):
            sender.run()

        self.assertEqual(len(ticks), 3)
        self.assertEqual(len(waits), 3)
        for delay in waits:
            self.assertGreater(delay, 0.0)
            self.assertLessEqual(delay, mod.RC_SEND_INTERVAL)

    def test_run_loop_sends_64_overrides_in_one_second(self):
        sender, _state, fake = _connected_sender()
        clock = FakeClock(100.0)
        ticks = []
        real_tick = sender.tick

        def tick(now):
            ticks.append(now)
            real_tick(now)
            if len(ticks) == 64:
                sender._stop_event.set()

        def wait(delay):
            clock.advance(delay)   # a real wait blocks for `delay`

        sender.tick = tick
        with patch.object(mod.time, "monotonic", clock), \
             patch.object(sender._stop_event, "wait", side_effect=wait):
            sender.run()

        self.assertEqual(len(ticks), 64)
        self.assertEqual(len(fake.rc), 64)
        self.assertAlmostEqual(clock.now - 100.0, 1.0)
        self.assertEqual(ticks[1] - ticks[0], mod.RC_SEND_INTERVAL)
        beats = [e for e in fake.events if e[0] == "heartbeat"]
        self.assertEqual(len(beats), 1)

    def test_run_loop_resyncs_instead_of_bursting_when_late(self):
        sender = mod.MAVLinkSender("udpout:127.0.0.1:14550", mod.ControllerState())
        clock = FakeClock(100.0)
        ticks = []
        waits = []

        def tick(now):
            ticks.append(now)
            if len(ticks) == 3:
                sender._stop_event.set()

        def wait(delay):
            waits.append(delay)
            # The first iteration stalled for 0.5 s, so the second is far late.
            clock.advance(0.5 if len(waits) == 1 else delay)

        sender.tick = tick
        with patch.object(mod.time, "monotonic", clock), \
             patch.object(sender._stop_event, "wait", side_effect=wait):
            sender.run()

        self.assertEqual(ticks[0], 100.0)
        self.assertEqual(ticks[1], 100.5)
        # Resynced to the stalled clock: one interval, not a burst of catch-up.
        self.assertTrue(all(d == mod.RC_SEND_INTERVAL for d in waits))


class TestMonotonicClock(unittest.TestCase):
    """Wall-clock steps must not touch the failsafe or the watchdog."""

    def test_state_timestamp_comes_from_monotonic(self):
        with patch.object(mod.time, "monotonic", return_value=1234.5):
            state = mod.ControllerState()
        self.assertEqual(state.last_input_ts, 1234.5)


if __name__ == "__main__":
    unittest.main()
