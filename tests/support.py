"""Shared test support: dependency stubs and headless fakes.

Import this module *before* ``gcs_gamepad``: it registers stand-ins in
``sys.modules`` for pygame, pymavlink and the GStreamer bindings whenever the
real packages are missing, so tests see the same module-level flags in CI as on
a bench. A real package is used whenever it is actually installed.

The fakes keep every test off the hardware:

- ``FakeJoystick`` stands in for a pygame joystick (axis API only).
- ``FakeMav`` stands in for a pymavlink connection and records every send.
- ``FakeClock`` is a monotonic clock the test moves by hand.
- ``Stdout`` captures what the HUD writes to ``sys.stdout``.
"""

import sys
from unittest.mock import MagicMock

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


class Stdout:
    """Minimal sys.stdout look-alike that records every written chunk."""

    def __init__(self):
        self.chunks = []

    def write(self, text):
        self.chunks.append(text)

    def flush(self):
        pass

    def text(self):
        return "".join(self.chunks)


class FakeClock:
    """A monotonic clock that only moves when the test says so."""

    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, dt):
        self.now += dt
        return self.now


class FakeMav:
    """pymavlink connection stand-in that records every send in order.

    ``connection.mav.mav.<msg>_send(...)`` is how the sender talks to pymavlink;
    pointing ``mav`` at the fake itself gives that shape. RC overrides can be
    made to fail either once on the ``raise_on``-th call, or on the next
    ``fail_rc`` calls.
    """

    def __init__(self, raise_on=None):
        self.events = []    # ("heartbeat",) ("rc", steer, thr) ("rc_failed",) ("close",)
        self.rc = []        # (steer, throttle) pairs sent successfully
        self.raise_on = raise_on
        self.fail_rc = 0    # raise on this many upcoming RC sends
        self.rc_calls = 0
        self.mav = self

    def heartbeat_send(self, *args):
        self.events.append(("heartbeat",))

    def rc_channels_override_send(self, target_sys, target_comp, ch1, ch2, ch3,
                                  *rest):
        self.rc_calls += 1
        if self.fail_rc or self.rc_calls == self.raise_on:
            self.fail_rc = max(0, self.fail_rc - 1)
            self.events.append(("rc_failed",))
            raise OSError("link dropped")
        self.rc.append((ch1, ch3))
        self.events.append(("rc", ch1, ch3))

    def close(self):
        self.events.append(("close",))


class FakeJoystick:
    """Headless pygame joystick stand-in exposing only the axis API."""

    def __init__(self, axes):
        self._axes = list(axes)

    def get_numaxes(self):
        return len(self._axes)

    def get_axis(self, index):
        return self._axes[index]  # raises IndexError, like pygame
