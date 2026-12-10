#!/usr/bin/env python3
"""
GCS Gamepad Controller — MAVLink RC Override via Gamepad
"""

import sys
import time
import argparse
import threading
import signal
import os
from collections import namedtuple
from datetime import datetime
try:
    import pygame
    PYGAME_AVAILABLE = True
except ImportError:
    pygame = None
    PYGAME_AVAILABLE = False

try:
    from pymavlink import mavutil
    PYMAVLINK_AVAILABLE = True
except ImportError:
    mavutil = None
    PYMAVLINK_AVAILABLE = False

try:
    import gi
    gi.require_version('Gst', '1.0')
    from gi.repository import Gst
    GSTREAMER_AVAILABLE = True
except (ImportError, ValueError):
    GSTREAMER_AVAILABLE = False

# ─── Configuration ────────────────────────────────────────────────────────────

DEFAULT_HOST        = "127.0.0.1"   # Vehicle IP (through WFB-NG relay)
DEFAULT_PORT        = 14550          # GCS-side WFB-NG port
DEFAULT_RECORD_DIR  = "recordings"  # relative: gitignored, never an absolute path
HEARTBEAT_INTERVAL  = 1.0           # seconds between heartbeats
RC_SEND_INTERVAL    = 0.015625      # seconds between RC overrides (64 Hz)
RC_TIMEOUT          = 0.5           # seconds without input → send neutral
LINK_RETRY_INTERVAL = 1.0           # seconds between MAVLink connect attempts
SYSTEM_ID           = 255           # GCS MAVLink system ID
HUD_INTERVAL        = 0.1           # seconds between HUD refreshes (10 Hz)

# 7" panel: the single source for letterboxing and the overlay font. Pango
# sizes are points; "Sans 30" is about a 40 px em box at 96 DPI, readable from
# arm's length on a 323 ppi panel. Do not go below 26.
PANEL_SIZE = (1920, 1200)
HUD_FONT   = "Sans 30"

# PWM range
MAV_MIN     = 1000
MAV_CENTRE  = 1500
MAV_MAX     = 2000

# Deadzone for analog sticks (0.0 – 1.0)
STICK_DEADZONE = 0.08

# Expo curve factor (0.0 = linear, 1.0 = full cubic expo)
STEERING_EXPO  = 0.5
THROTTLE_EXPO  = 0.5

# Gamepad mapping. One table feeds both button dispatch and the on-screen
# legend, so the two can never drift apart. BUTTONS entries are
# (index, label on the pad, action shown in the legend).
AXES = {
    "steer":   0,   # Left stick X
    "forward": 4,   # Right trigger, forward
    "reverse": 5,   # Left trigger, reverse
}

BUTTONS = {
    "arm":    (7, "R1", "Arm"),
    "disarm": (6, "L1", "Disarm"),
    "estop":  (1, "B",  "Emergency STOP"),
}

BUTTONS_BY_INDEX = {
    index: action for action, (index, _label, _text) in BUTTONS.items()
}

# Trigger axes must rest at -1.0 (SDL2/pygame convention). A driver that
# reports 0..1 would map "released" to half throttle.
TRIGGER_REST_MAX = 0.3

# ─── ANSI colour helpers ──────────────────────────────────────────────────────

RESET  = "\033[0m"
BOLD   = "\033[1m"
RED    = "\033[31m"
GREEN  = "\033[32m"
YELLOW = "\033[33m"
CYAN   = "\033[36m"
GREY   = "\033[90m"

def clr(text, *codes): return "".join(codes) + str(text) + RESET

# ─── Utility functions ────────────────────────────────────────────────────────

def apply_deadzone(value: float, deadzone: float) -> float:
    """Remove stick drift within deadzone, rescale remaining range to 0–1."""
    if abs(value) < deadzone:
        return 0.0
    sign = 1 if value > 0 else -1
    return sign * (abs(value) - deadzone) / (1.0 - deadzone)

def apply_expo(value: float, expo: float) -> float:
    """Blend linear and cubic response. expo=0 → linear, expo=1 → full cubic."""
    return expo * (value ** 3) + (1.0 - expo) * value

def axis_to_mav(value: float, deadzone: float = STICK_DEADZONE,
                expo: float = 0.0, invert: bool = False) -> int:
    """Convert a normalised axis value (-1..+1) to a mavlink value."""
    v = apply_deadzone(value, deadzone)
    v = apply_expo(v, expo)
    if invert:
        v = -v
    mav = int(MAV_CENTRE + v * (MAV_MAX - MAV_CENTRE))
    return max(MAV_MIN, min(MAV_MAX, mav))

def trigger_to_mav(forward: float, reverse: float, expo: float = 0.0) -> int:
    """
    Convert two trigger axes (each 0..1 after normalisation) to a mavlink value.
    Forward  → above centre (1500–2000)
    Reverse  → below centre (1000–1500)
    """
    fwd = max(0.0, forward)
    rev = max(0.0, reverse)
    # Net value in -1..+1 (forward positive)
    net = fwd - rev
    net = apply_expo(net, expo)
    mav = int(MAV_CENTRE + net * (MAV_MAX - MAV_CENTRE))
    return max(MAV_MIN, min(MAV_MAX, mav))

def mav_bar(pwm: int, width: int = 20) -> str:
    """Render a visual bar for a MavLink value."""
    ratio = (pwm - MAV_MIN) / (MAV_MAX - MAV_MIN)
    filled = int(ratio * width)
    bar = "█" * filled + "░" * (width - filled)
    return f"[{bar}]"

def axis_or(js, index: int, default: float) -> float:
    """Read axis ``index``, or ``default`` when the pad has too few axes.

    pygame raises ``IndexError`` for a missing axis; a pad with four axes is
    common enough that the main loop must not die on it.
    """
    return js.get_axis(index) if js.get_numaxes() > index else default

def read_controls(js):
    """Sample the sticks; return (steering µs, throttle µs, stick active)."""
    raw_steer = axis_or(js, AXES["steer"], 0.0)
    # Triggers rest at -1.0 and are normalised to 0..1.
    forward = (axis_or(js, AXES["forward"], -1.0) + 1.0) / 2.0
    reverse = (axis_or(js, AXES["reverse"], -1.0) + 1.0) / 2.0

    steer_mav = axis_to_mav(raw_steer, expo=STEERING_EXPO)
    thr_mav = trigger_to_mav(forward, reverse, expo=THROTTLE_EXPO)
    active = (
        abs(apply_deadzone(raw_steer, STICK_DEADZONE)) > 0
        or thr_mav != MAV_CENTRE
    )
    return steer_mav, thr_mav, active

def trigger_range_warnings(js) -> list[str]:
    """Warn about triggers that do not rest at -1.0 (a 0..1 driver is unsafe)."""
    warnings = []
    for name in ("forward", "reverse"):
        raw = axis_or(js, AXES[name], -1.0)
        normalized = (raw + 1.0) / 2.0
        if normalized > TRIGGER_REST_MAX:
            warnings.append(
                f"  WARNING: {name} trigger rests at {raw:+.2f} "
                f"(normalised {normalized:.2f}), expected -1.00 — "
                "run --calibrate."
            )
    return warnings

# ─── GStreamer stream managers ────────────────────────────────────────────────

# Section 5: every input is a stream, and one codec table describes how to
# depacketise it. Adding a codec is one entry here; adding a stream is one
# STREAMS entry or one --stream flag.
Codec = namedtuple("Codec", "caps depay parse decoder")
StreamSpec = namedtuple("StreamSpec", "name port codec kind display")

CODECS = {
    "h264": Codec(
        caps="application/x-rtp, media=video, encoding-name=H264, payload=96",
        depay="rtph264depay",
        parse="h264parse",
        decoder="avdec_h264",
    ),
    "h265": Codec(
        caps="application/x-rtp, media=video, encoding-name=H265, payload=98",
        depay="rtph265depay",
        parse="h265parse",
        decoder="avdec_h265",
    ),
    "opus": Codec(
        caps="application/x-rtp, media=audio, encoding-name=OPUS, payload=97",
        depay="rtpopusdepay",
        parse="opusparse",
        decoder="opusdec",
    ),
}

FPV_PORT = 5600
FPV_CODEC = CODECS["h264"]

# A bare run behaves as it always has: one FPV video stream, displayed.
STREAMS = {
    "fpv": StreamSpec("fpv", FPV_PORT, "h264", "video", display=True),
}

STREAM_USAGE = "NAME:PORT:CODEC:KIND[:display]"


def build_pipeline(port, codec, kind="video", *, record_path=None,
                   panel_size=PANEL_SIZE, hud=False, fullscreen=False,
                   display=True) -> str:
    """Return a ``gst_parse_launch`` description for one RTP stream.

    Pure string work: no GStreamer call and no filesystem access, so the
    pipeline structure is testable without a display. ``record_path`` adds a
    Matroska recording branch; without it there is no ``tee`` at all. A video
    stream with ``display=False`` is still constructed, but only drops packets:
    the port stays visibly in use without paying for a decoder.
    """
    if kind not in ("video", "audio"):
        raise ValueError(f"unknown stream kind: {kind!r}")

    source = (
        f"udpsrc port={port} caps='{codec.caps}' "
        f"! rtpjitterbuffer latency=50 ! {codec.depay} ! {codec.parse}"
    )

    if kind == "audio":
        # Audio always decodes and plays. ``display``, ``hud``, ``fullscreen``
        # and ``panel_size`` are video-only, so the audio branch never consults
        # them: no fakesink, no overlay, no letterbox. ``autoaudiosink`` keeps
        # its default sync so the sound card paces playback.
        chain = [codec.decoder, "audioconvert", "audioresample", "autoaudiosink"]
    elif not display:
        return f"{source} ! fakesink sync=false"
    else:
        width, height = panel_size
        chain = [
            codec.decoder,
            "videoconvert",
            "videoscale add-borders=true",
            f"video/x-raw,width={width},height={height}",
        ]
        if hud:
            chain.append(
                f'textoverlay name=hud markup=true font-desc="{HUD_FONT}" '
                "shaded-background=true halignment=left valignment=bottom "
                "xpad=24 ypad=16"
            )
        if fullscreen:
            chain.append("xvimagesink name=vsink fullscreen=true sync=false")
        else:
            chain.append("autovideosink sync=false")

    display_chain = " ! ".join(chain)
    if record_path is None:
        return f"{source} ! {display_chain}"

    return (
        f"{source} ! tee name=t "
        f"t. ! queue leaky=downstream ! {display_chain} "
        f"t. ! queue ! matroskamux ! filesink location={record_path}"
    )


def build_stream_pipeline(spec, **opts) -> str:
    """Resolve ``spec.codec`` in CODECS and forward to build_pipeline()."""
    try:
        codec = CODECS[spec.codec]
    except KeyError:
        raise ValueError(f"unknown codec: {spec.codec!r}") from None
    return build_pipeline(spec.port, codec, spec.kind, display=spec.display, **opts)


def parse_stream_spec(text: str) -> StreamSpec:
    """Parse ``NAME:PORT:CODEC:KIND[:display]`` into a StreamSpec.

    Raises ValueError with a one-line reason; argparse turns that into a usage
    error. ``display`` starts False and only the video-only ``:display`` flag
    sets it. Audio streams always decode and play, so they never take the flag
    and their ``display`` field stays False.
    """
    parts = text.split(":")
    if len(parts) not in (4, 5):
        raise ValueError(f"stream {text!r}: expected {STREAM_USAGE}")

    name, port_text, codec_name, kind = parts[:4]
    if not name:
        raise ValueError(f"stream {text!r}: name must not be empty")

    try:
        port = int(port_text)
    except ValueError:
        raise ValueError(
            f"stream {text!r}: port {port_text!r} is not an integer"
        ) from None
    if not 1 <= port <= 65535:
        raise ValueError(f"stream {text!r}: port {port} out of range 1..65535")

    codec = CODECS.get(codec_name)
    if codec is None:
        known = ", ".join(CODECS)
        raise ValueError(
            f"stream {text!r}: unknown codec {codec_name!r} (known: {known})"
        )

    if kind not in ("video", "audio"):
        raise ValueError(f"stream {text!r}: kind must be video or audio, not {kind!r}")
    if f"media={kind}" not in codec.caps:
        raise ValueError(f"stream {text!r}: codec {codec_name!r} is not a {kind} codec")

    display = False
    if len(parts) == 5:
        if parts[4] != "display":
            raise ValueError(
                f"stream {text!r}: expected ':display', got {parts[4]!r}"
            )
        if kind != "video":
            raise ValueError(
                f"stream {text!r}: audio streams always play; ':display' is video only"
            )
        display = True

    return StreamSpec(name, port, codec_name, kind, display)


def stream_spec_argument(text: str) -> StreamSpec:
    """argparse ``type=`` adapter: a bad spec becomes a normal usage error."""
    try:
        return parse_stream_spec(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


class VideoManager:
    def __init__(self, spec: StreamSpec | None = None, *, enabled: bool = True,
                 record_path: str | None = None, fullscreen: bool = False,
                 hud: bool = False, panel_size=PANEL_SIZE):
        """Store configuration only: no GStreamer, no thread, no file I/O."""
        self.spec        = spec if spec is not None else STREAMS["fpv"]
        self.requested   = enabled
        self.record_path = record_path
        self.fullscreen  = fullscreen
        self.hud         = hud
        self.panel_size  = panel_size

        self.enabled         = False
        self.running         = False
        self.pipeline        = None
        self.thread          = None
        self.output_file_str = ""
        self._stop_event     = threading.Event()

    @property
    def port(self) -> int:
        return self.spec.port

    def start(self) -> bool:
        if not self.requested:
            return False
        if not GSTREAMER_AVAILABLE:
            print(clr("  [Video] GStreamer unavailable (pip install pygobject).", GREY))
            return False

        record_file = None
        if self.record_path:
            os.makedirs(self.record_path, exist_ok=True)
            ts = datetime.now().strftime('%Y%m%d_%H%M%S')
            record_file = os.path.join(self.record_path, f"{ts}.mkv")
            self.output_file_str = record_file

        pipeline_str = build_stream_pipeline(
            self.spec,
            record_path=record_file,
            panel_size=self.panel_size,
            hud=self.hud,
            fullscreen=self.fullscreen,
        )

        try:
            Gst.init(None)
            self.pipeline = Gst.parse_launch(pipeline_str)
        except Exception as e:
            # init fails when gi is installed but the GStreamer runtime is
            # missing; parse fails when an element is absent. Both leave the
            # stream disabled so the terminal HUD takes over.
            print(clr(f"\n  {self.spec.name} GStreamer error: {e}", RED))
            return False
        if not self.pipeline:
            return False

        self.enabled = True
        self.running = True
        if record_file:
            print(clr(f"  {self.spec.name}: display + recording to {record_file}", GREEN))
        else:
            print(clr(
                f"  {self.spec.name}: {self.spec.kind} on UDP {self.spec.port}", GREEN
            ))

        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return True

    def _run(self):
        self.pipeline.set_state(Gst.State.PLAYING)
        bus = self.pipeline.get_bus()
        while not self._stop_event.is_set():
            msg = bus.timed_pop_filtered(
                50 * Gst.MSECOND,
                Gst.MessageType.ERROR | Gst.MessageType.EOS,
            )
            if not self.handle_bus_message(msg):
                break
        self.pipeline.set_state(Gst.State.NULL)
        print("[VideoThread] Video loop stopped.")

    def set_hud(self, markup: str) -> bool:
        """Push Pango markup into the pipeline's ``hud`` textoverlay.

        Called from the main thread at 10 Hz; GStreamer property writes are
        thread-safe, so the video thread only runs the bus watch. Returns
        False when there is no live overlay, which makes the caller fall back
        to the terminal HUD.
        """
        if not self.enabled or self.pipeline is None:
            return False
        try:
            overlay = self.pipeline.get_by_name("hud")
            if overlay is None:
                return False
            overlay.set_property("text", markup)
        except Exception:
            return False
        return True

    def handle_bus_message(self, msg) -> bool:
        """Handle one bus message; return False when the stream is finished."""
        if msg is None:
            return True
        if msg.type == Gst.MessageType.EOS:
            print(clr("\n  [Video] Feed ended (EOS).", RED))
            self._stop_event.set()
            return False
        if msg.type == Gst.MessageType.ERROR:
            err, debug = msg.parse_error()
            print(clr(f"\n  [Video] Pipeline error: {err} — {debug}", RED))
            self._stop_event.set()
            return False
        return True

    def finished(self) -> bool:
        """True once the bus loop has stopped on EOS or an error.

        The main loop polls this to route a dead video feed through the one
        shutdown path. A manager that never started (``--no-video``, no
        GStreamer) is not "finished": it never ran, and the terminal HUD is
        the whole display.
        """
        return self.enabled and self._stop_event.is_set()

    def stop(self):
        if not self.enabled or not self.running:
            return
        print(clr("\n  Stopping video display / recording ...", YELLOW))
        self._stop_event.set()
        if self.pipeline:
            self.pipeline.send_event(Gst.Event.new_eos())
        if self.thread:
            self.thread.join(timeout=3.0)
        self.running = False

# ─── Controller state ─────────────────────────────────────────────────────────

class ControllerState:
    def __init__(self):
        self.steering_mav  = MAV_CENTRE
        self.throttle_mav  = MAV_CENTRE
        self.armed         = False
        self.estop         = False
        self.last_input_ts = time.monotonic()
        # RLock, not Lock: SIGINT lands on the main thread, which may already
        # hold this lock inside tick() or hud_rows(). shutdown() then calls
        # safe_neutral() on the same thread, and a plain Lock would deadlock
        # the shutdown. Cross-thread exclusion is unchanged.
        self.lock          = threading.RLock()

    def safe_neutral(self):
        with self.lock:
            self.steering_mav = MAV_CENTRE
            self.throttle_mav = MAV_CENTRE


def apply_button(state: ControllerState, index: int):
    """Apply one button press from BUTTONS; return the action name or None."""
    action = BUTTONS_BY_INDEX.get(index)
    if action is None:
        return None
    with state.lock:
        if action == "arm":
            state.armed = True
            state.estop = False
        elif action == "disarm":
            state.armed = False
            state.estop = False
            state.steering_mav = MAV_CENTRE
            state.throttle_mav = MAV_CENTRE
        elif action == "estop":
            state.estop = True
            state.armed = False
            state.steering_mav = MAV_CENTRE
            state.throttle_mav = MAV_CENTRE
    return action

# ─── MAVLink sender thread ────────────────────────────────────────────────────

LINK_UP   = "up"
LINK_DOWN = "down"


class MAVLinkSender(threading.Thread):
    """Sends RC overrides at 64 Hz and a heartbeat at 1 Hz on a monotonic clock.

    A dead link must never kill the thread: ``connect()`` and every send report
    failure through ``link_state``, and ``run()`` retries the connection once a
    second until it comes back. The main thread renders ``link_state`` in the
    HUD, so a silent sender cannot look like a live vehicle.
    """

    def __init__(self, connection_str: str, state: ControllerState, bench: bool = False):
        super().__init__(daemon=True)
        self.conn_str        = connection_str
        self.state           = state
        self.bench           = bench
        self.mav             = None
        self.link_state      = LINK_DOWN
        self._stop_event     = threading.Event()
        self._next_connect   = 0.0   # monotonic deadlines
        self._next_heartbeat = 0.0

    def connect(self) -> bool:
        """Open the MAVLink socket; return True on success. Never raises."""
        if not PYMAVLINK_AVAILABLE:
            self.mav = None
            self.link_state = LINK_DOWN
            print(clr("  MAVLink unavailable (pip install pymavlink); retrying ...", RED))
            return False
        # ── use udpout: so pymavlink SENDS to the target rather than binding as
        #    a server.  "udp:" binds a listener; WFB-NG never sees anything.
        try:
            self.mav = mavutil.mavlink_connection(
                self.conn_str,
                source_system=SYSTEM_ID,
                source_component=mavutil.mavlink.MAV_COMP_ID_MISSIONPLANNER,
            )
        except Exception as e:
            self.mav = None
            self.link_state = LINK_DOWN
            print(clr(f"  MAVLink connect to {self.conn_str} failed: {e} — retrying", RED))
            return False
        self.link_state = LINK_UP
        print(clr(f"  MAVLink connection established ({self.conn_str}).", GREEN))
        return True

    def send_heartbeat(self):
        self.mav.mav.heartbeat_send(
            mavutil.mavlink.MAV_TYPE_GCS,
            mavutil.mavlink.MAV_AUTOPILOT_INVALID,
            0, 0, 0,
        )

    def send_rc_override(self, steer: int, throttle: int):
        self.mav.mav.rc_channels_override_send(
            0,          # target_system    (vehicle)
            0,          # target_component — 0 = broadcast; using 1 causes some
                        #                    FCs to silently discard the message
            steer,      # ch1  – steering
            0,          # ch2  – unused (pass-through)
            throttle,   # ch3  – throttle / ESC
            0,          # ch4  – unused
            0,          # ch5  – unused
            0,          # ch6  – unused
            0,          # ch7  – unused
            0,          # ch8  – unused
        )

    def _transmit(self, label: str, send) -> bool:
        """Run one send; a failure marks the link down instead of raising."""
        try:
            send()
        except Exception as e:
            if self.link_state != LINK_DOWN:
                print(clr(f"\n  {label} error: {e} — link down, retrying ...", RED))
            self.link_state = LINK_DOWN
            return False
        self.link_state = LINK_UP
        return True

    def override_values(self, now: float) -> tuple[int, int]:
        """The (steer, throttle) µs values this tick must send, after failsafes."""
        with self.state.lock:
            armed   = self.state.armed
            estop   = self.state.estop
            steer   = self.state.steering_mav
            thr     = self.state.throttle_mav
            last_in = self.state.last_input_ts

        # Disarmed, estop, or no stick input for RC_TIMEOUT → neutral.
        # --bench disables the input watchdog: the operator accepted that risk
        # on a bench, and robocontrol's watchdog still protects the hardware.
        if estop or not armed:
            return MAV_CENTRE, MAV_CENTRE
        if not self.bench and now - last_in > RC_TIMEOUT:
            return MAV_CENTRE, MAV_CENTRE
        return steer, thr

    def tick(self, now: float) -> None:
        """One iteration at monotonic time ``now``: heartbeat if due, then RC.

        Never raises. While there is no socket the tick only retries the
        connection every LINK_RETRY_INTERVAL.
        """
        if self.mav is None:
            if now >= self._next_connect:
                self._next_connect = now + LINK_RETRY_INTERVAL
                self.connect()
            return

        if now >= self._next_heartbeat:
            self._next_heartbeat = now + HEARTBEAT_INTERVAL
            self._transmit("Heartbeat", self.send_heartbeat)

        steer, thr = self.override_values(now)
        self._transmit("RC send", lambda: self.send_rc_override(steer, thr))

    def run(self):
        """Deadline loop: one tick per RC_SEND_INTERVAL, 64 Hz wall clock."""
        next_send = time.monotonic()
        while not self._stop_event.is_set():
            now = time.monotonic()
            self.tick(now)
            next_send += RC_SEND_INTERVAL
            if next_send <= now:      # fell behind: resync, do not burst
                next_send = now + RC_SEND_INTERVAL
            self._stop_event.wait(max(0.0, next_send - time.monotonic()))

    def stop(self, timeout: float = 1.0):
        """Stop the loop, then send one neutral override last and close.

        Joining before the neutral matters: a tick still in flight could
        otherwise re-send an armed value after the link was neutralised.
        """
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout)
        if self.mav is not None:
            try:
                self.send_rc_override(MAV_CENTRE, MAV_CENTRE)
            except Exception:
                pass
            close = getattr(self.mav, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            self.mav = None
        self.link_state = LINK_DOWN

# ─── Calibration helper ───────────────────────────────────────────────────────

def format_calibration_line(axes, buttons) -> str:
    """Two-line live readout: axes that are off rest in yellow, pressed buttons
    in green. Pure formatting, so the calibration output is testable headless."""
    return (
        "  Axes: " + "  ".join(
            clr(f"[{i}]={v:+.2f}", YELLOW if abs(v) > 0.1 else GREY)
            for i, v in enumerate(axes)
        )
        + "\n  Btns: " + "  ".join(
            clr(f"[{i}]", GREEN if b else GREY)
            for i, b in enumerate(buttons)
        )
    )


def run_calibration():
    if not PYGAME_AVAILABLE:
        print(clr("  pygame is not available (pip install pygame).", RED))
        return
    pygame.init()
    pygame.joystick.init()
    if pygame.joystick.get_count() == 0:
        print(clr("  No gamepad found.", RED))
        return

    js = pygame.joystick.Joystick(0)
    js.init()
    print(clr(f"\n  Calibrating: {js.get_name()}", CYAN))
    print(clr(f"  Axes: {js.get_numaxes()}   Buttons: {js.get_numbuttons()}\n", GREY))
    print("  Move each axis / press each button. Press Ctrl+C to exit.\n")

    try:
        while True:
            pygame.event.pump()
            axes    = [js.get_axis(i) for i in range(js.get_numaxes())]
            buttons = [js.get_button(i) for i in range(js.get_numbuttons())]
            line = format_calibration_line(axes, buttons)
            sys.stdout.write("\033[2A\033[J" + line + "\n")
            time.sleep(0.1)
    except KeyboardInterrupt:
        print("\n\n  Calibration done.")
    finally:
        pygame.quit()

# ─── HUD display ─────────────────────────────────────────────────────────────


def legend_rows() -> list[str]:
    """Control legend, generated from AXES and BUTTONS so it cannot drift."""
    entries = [
        (f"axis {AXES['steer']}", "Steering"),
        (f"axes {AXES['reverse']}/{AXES['forward']}", "Throttle reverse / forward"),
    ]
    entries += [
        (f"button {index} ({label})", action)
        for index, label, action in BUTTONS.values()
    ]
    entries.append(("Ctrl+C", "Quit"))
    width = max(len(left) for left, _ in entries)
    return [f"   {left:<{width}}  → {action}" for left, action in entries]


# Row styles are renderer-independent: hud_rows() names a style, render_ansi
# maps it to ANSI codes and render_pango to a markup span.
ANSI_STYLES = {
    "ok":     (GREEN, BOLD),
    "warn":   (YELLOW, BOLD),
    "error":  (RED, BOLD),
    "value":  (YELLOW,),
    "muted":  (GREY,),
    "legend": (GREY,),
}

PANGO_STYLES = {
    "ok":     'foreground="lime" weight="bold" size="x-large"',
    "warn":   'foreground="yellow" weight="bold" size="x-large"',
    "error":  'foreground="red" weight="bold" size="x-large"',
    "value":  'foreground="#ffe066"',
    "muted":  'foreground="#b0b0b0"',
    "legend": 'foreground="#909090"',
}


def recording_label(video_mgr) -> str | None:
    """One-line recording state for the HUD, or None when not recording."""
    path = getattr(video_mgr, "output_file_str", "")
    if not getattr(video_mgr, "enabled", False) or not path:
        return None
    name = os.path.basename(path)
    if getattr(video_mgr, "running", False):
        return f"REC {datetime.now():%H:%M:%S} {name}"
    return f"REC [SAVED] {name}"


def hud_rows(
    state: ControllerState,
    ctx: dict,
    link: str,
    rec: str | None = None,
) -> list[tuple[str, str]]:
    """The HUD as logical ``(text, style)`` rows, shared by both renderers.

    Four rows plus the key legend: status, steering, throttle, and a
    connection/video/recording line. The legend is only useful before arming,
    so it is dropped once the vehicle is live.
    """
    with state.lock:
        steer = state.steering_mav
        thr   = state.throttle_mav
        armed = state.armed
        estop = state.estop

    if estop:
        status, style = " ● ESTOP ", "error"
    elif armed and ctx.get("bench", False):
        status, style = " ● ARMED (--bench) ", "ok"
    elif armed:
        status, style = " ● ARMED ", "ok"
    else:
        index, label, _action = BUTTONS["arm"]
        status, style = (
            f" ○ DISARMED — press {label} (button {index}) to arm! ", "warn"
        )

    link_text = "link up" if link == LINK_UP else "link DOWN — retrying"
    port = ctx.get("video_port")
    video_text = f"video {port}" if port else "video off"
    info = "  ·  ".join(
        [ctx.get("conn_str", "?"), ctx.get("js_name", "?"), link_text, video_text]
    )
    if rec:
        info += "  ·  " + rec

    rows = [
        (status, style),
        (f"Steering CH1 {steer:4d}µs  {mav_bar(steer)}", "value"),
        (f"Throttle CH3 {thr:4d}µs  {mav_bar(thr)}", "value"),
        (info, "muted"),
    ]
    if not armed:
        rows.extend((row, "legend") for row in legend_rows())
    return rows


def render_ansi(rows: list[tuple[str, str]]) -> str:
    """Terminal renderer: clear the screen, home, draw the rows in colour."""
    lines = [
        "  " + clr(text, *ANSI_STYLES.get(style, ()))
        for text, style in rows
    ]
    return "\033[2J\033[H" + "\n".join(lines) + "\n"


def escape_markup(text: str) -> str:
    """Escape Pango markup metacharacters in interpolated HUD values."""
    return (
        str(text).replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def render_pango(rows: list[tuple[str, str]]) -> str:
    """Video renderer: Pango markup for ``textoverlay markup=true``."""
    lines = []
    for text, style in rows:
        escaped = escape_markup(text)
        attrs = PANGO_STYLES.get(style)
        lines.append(f"<span {attrs}>{escaped}</span>" if attrs else escaped)
    return "\n".join(lines)


def video_managers(video_mgr) -> tuple:
    """Accept one manager or a sequence of them; always return a tuple."""
    if video_mgr is None:
        return ()
    if isinstance(video_mgr, (list, tuple)):
        return tuple(video_mgr)
    return (video_mgr,)


def refresh_hud(state: ControllerState, video_mgr, hud_ctx: dict):
    """Draw once: every live video overlay, else the terminal fallback.

    Called from the main loop at ``HUD_INTERVAL`` (10 Hz). ``video_mgr`` is one
    manager or a list of them; the recording label comes from whichever stream
    is recording (only the FPV stream can). Both outputs come from the same
    ``hud_rows()``, so the fallback cannot show stale content.
    """
    managers = video_managers(video_mgr)
    link = getattr(hud_ctx.get("sender"), "link_state", LINK_DOWN)
    rec = next(filter(None, map(recording_label, managers)), None)
    rows = hud_rows(state, hud_ctx, link, rec)

    markup = render_pango(rows)
    shown = False
    for mgr in managers:
        if mgr.enabled and mgr.set_hud(markup):
            shown = True
    if shown:
        return
    sys.stdout.write(render_ansi(rows))
    sys.stdout.flush()


# ─── Main loop ────────────────────────────────────────────────────────────────

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="GCS Gamepad Controller")
    parser.add_argument("--host",      default=DEFAULT_HOST, help="Vehicle IP or hostname")
    parser.add_argument("--port",      default=DEFAULT_PORT, type=int, help="UDP port")
    parser.add_argument("--calibrate", action="store_true",  help="Run axis/button calibration tool")
    parser.add_argument("--bench",     action="store_true",
                        help="Bench only: arm at startup, arm gate and 0.5 s input watchdog off")
    parser.add_argument("--no-video",  action="store_true",  help="Disable the FPV video window (terminal HUD only)")
    parser.add_argument("--fullscreen", action="store_true",
                        help="Ask the video sink to go fullscreen (xvimagesink)")
    parser.add_argument("--record",    nargs="?", const=DEFAULT_RECORD_DIR,
                        default=None, metavar="DIR",
                        help=f"Record the FPV stream to DIR (default ./{DEFAULT_RECORD_DIR})")
    parser.add_argument("--stream",    action="append", type=stream_spec_argument,
                        default=None, metavar=STREAM_USAGE,
                        help="Add or replace a stream, e.g. "
                             "audio:5601:opus:audio or "
                             "rear:5602:h264:video:display (repeatable)")
    return parser.parse_args(argv)


def resolve_streams(args) -> dict[str, StreamSpec]:
    """The run's stream table: defaults plus ``--stream``, name-replacing.

    Returns a copy so a run never mutates the module-level table, and keeps
    insertion order so the FPV stream is still built first.
    """
    streams = dict(STREAMS)
    for spec in getattr(args, "stream", None) or ():
        streams[spec.name] = spec
    return streams


def build_stream_managers(streams, *, video_enabled: bool = True,
                          record_path: str | None = None,
                          fullscreen: bool = False,
                          panel_size=PANEL_SIZE) -> dict[str, VideoManager]:
    """One VideoManager per stream, each with its own pipeline and thread.

    ``--no-video`` disables every video stream but leaves audio playing.
    ``--record`` and ``--fullscreen`` apply to the FPV stream only, per
    section 4. Every displayed video stream gets the HUD overlay.
    """
    managers = {}
    for name, spec in streams.items():
        is_video = spec.kind == "video"
        is_fpv   = name == "fpv"
        managers[name] = VideoManager(
            spec,
            enabled=video_enabled if is_video else True,
            record_path=record_path if (is_fpv and is_video) else None,
            fullscreen=fullscreen if (is_fpv and is_video) else False,
            hud=is_video and spec.display and video_enabled,
            panel_size=panel_size,
        )
    return managers


def resolve_video_options(args):
    """Apply the section-4 flag rules; return ``(video, record_path, fullscreen)``.

    ``--no-video`` disables the FPV stream, so ``--record`` has nothing to
    record: warn once and drop the path rather than silently writing nothing.
    Fullscreen then has no effect, so it too is cleared.
    """
    if args.no_video:
        if args.record:
            print(clr("  --record ignored: --no-video disables the FPV stream.", YELLOW))
        return False, None, False
    return True, args.record, args.fullscreen


def tick(events, js, state: ControllerState, video_mgr,
         hud_ctx: dict) -> bool:
    """One main-loop iteration; return False when the window was closed.

    ``hud_ctx`` is what the HUD needs beyond the live state: ``js_name``,
    ``conn_str``, the ``bench`` flag, the ``video_port`` and the ``sender``
    whose ``link_state`` is reported. It also carries ``last_hud_ts``, so the
    HUD refresh stays at ``HUD_INTERVAL`` inside the 60 Hz loop. ``video_mgr``
    is one manager or the list of displayed streams. Splitting the loop body
    out means button dispatch, axis handling and the HUD refresh are unit tests
    with synthetic events and a stub pad.
    """
    for event in events:
        if event.type == pygame.QUIT:
            return False
        if event.type == pygame.JOYBUTTONDOWN:
            if apply_button(state, event.button) == "estop":
                print(clr("\n  ⚠  EMERGENCY STOP", RED, BOLD))

    now = time.monotonic()
    steer_mav, thr_mav, stick_active = read_controls(js)
    with state.lock:
        state.steering_mav = steer_mav
        state.throttle_mav = thr_mav
        if stick_active:
            state.last_input_ts = now

    if now - hud_ctx.get("last_hud_ts", 0.0) >= HUD_INTERVAL:
        hud_ctx["last_hud_ts"] = now
        refresh_hud(state, video_mgr, hud_ctx)
    return True


def shutdown(state: ControllerState, sender: MAVLinkSender,
             video_mgr, reason: str = "shutdown"):
    """The one exit path: neutral, stop sender, stop video, quit pygame, exit 0.

    SIGINT, SIGTERM, the window close button and a dead video stream all land
    here, so the vehicle is always left with a neutral override on the wire and
    the sender is joined before the final neutral is sent. ``video_mgr`` is one
    manager or every stream's manager.
    """
    print(clr(f"\n\n  Shutting down ({reason}) — sending neutral...", YELLOW))
    state.safe_neutral()
    sender.stop()
    for mgr in video_managers(video_mgr):
        mgr.stop()
    if PYGAME_AVAILABLE:
        pygame.quit()
    sys.exit(0)


def main():
    args = parse_args()

    if args.calibrate:
        run_calibration()
        return

    if not PYGAME_AVAILABLE or not PYMAVLINK_AVAILABLE:
        print(clr("\n  ERROR: pygame and pymavlink are required to run the "
                  "controller (pip install pygame pymavlink).\n", RED))
        sys.exit(1)

    video_enabled, record_path, fullscreen = resolve_video_options(args)
    streams = resolve_streams(args)
    managers = build_stream_managers(
        streams,
        video_enabled=video_enabled,
        record_path=record_path,
        fullscreen=fullscreen,
    )
    fpv_mgr = managers["fpv"]
    all_mgrs = list(managers.values())
    hud_mgrs = [mgr for mgr in all_mgrs if mgr.hud]

    # ── Init pygame & video management ─────────────────────────────────────
    pygame.init()
    pygame.joystick.init()

    if pygame.joystick.get_count() == 0:
        print(clr("\n  ERROR: No gamepad detected. Plug in a controller and retry.\n", RED))
        sys.exit(1)

    js = pygame.joystick.Joystick(0)
    js.init()
    js_name = js.get_name()
    print(clr(f"\n  Gamepad detected: {js_name}", GREEN))
    print(clr(f"  Axes: {js.get_numaxes()}   Buttons: {js.get_numbuttons()}\n", GREY))

    for warning in trigger_range_warnings(js):
        print(clr(warning, YELLOW))

    conn_str = f"udpout:{args.host}:{args.port}"

    # ── State & sender ───────────────────────────────────────────────────────
    # --bench has exactly three effects, and this block is all of them: the
    # sticks are live from the first tick (no arm button to press), the HUD
    # says ARMED (--bench), and the sender turns off the 0.5 s input watchdog.
    # Bench only; robocontrol's own watchdog still protects the hardware.
    state = ControllerState()
    if args.bench:
        state.armed = True
    sender = MAVLinkSender(conn_str, state, bench=args.bench)
    hud_ctx = {
        "js_name":     js_name,
        "conn_str":    conn_str,
        "bench":       args.bench,
        "sender":      sender,
        "video_port":  None,
        "last_hud_ts": 0.0,
    }

    def on_signal(signum, frame):
        shutdown(state, sender, all_mgrs, signal.Signals(signum).name)

    signal.signal(signal.SIGINT,  on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    for mgr in all_mgrs:
        mgr.start()
    hud_ctx["video_port"] = fpv_mgr.port if fpv_mgr.enabled else None
    sender.start()

    clock = pygame.time.Clock()

    while True:
        if not tick(pygame.event.get(), js, state, hud_mgrs, hud_ctx):
            shutdown(state, sender, all_mgrs, "window closed")
        if any(mgr.finished() for mgr in all_mgrs):
            shutdown(state, sender, all_mgrs, "video stream ended")
        clock.tick(60)  # 60 fps UI refresh

# ─── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    main()