#!/usr/bin/env python3
"""MAVLinkSender: connect, cadence, failsafes, stop ordering."""

import os
import sys
import unittest
from unittest.mock import patch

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
        with patch.object(mod.sys, "stdout", Stdout()):
            sender.tick(100.0)
        self.assertEqual(sender.link_state, mod.LINK_DOWN)
        with patch.object(mod.sys, "stdout", Stdout()):
            sender.tick(100.1)
        self.assertEqual(sender.link_state, mod.LINK_UP)

    def test_repeated_failure_logs_once(self):
        sender, _state, fake = _connected_sender()
        fake.fail_rc = 3
        out = Stdout()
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


class TestMonotonicClock(unittest.TestCase):
    """Wall-clock steps must not touch the failsafe or the watchdog."""

    def test_state_timestamp_comes_from_monotonic(self):
        with patch.object(mod.time, "monotonic", return_value=1234.5):
            state = mod.ControllerState()
        self.assertEqual(state.last_input_ts, 1234.5)


if __name__ == "__main__":
    unittest.main()
