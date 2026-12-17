# basetation design and implementation plan

Single-operator ground station for a WFB-NG linked RC vehicle. One Python
script drives a gamepad, sends MAVLink `RC_CHANNELS_OVERRIDE` to the vehicle
over the WFB-NG relay, and shows the FPV video feed on a 7" 1920x1200 panel.

This document replaces `docs/ui-design.md`, which described a GTK4 unified
window that was never built. It records how the system works today, the
defects to fix, the simplification plan, and the ordered steps to get there.

Contents

1. [Architecture](#1-architecture)
2. [Defects to fix](#2-defects-to-fix)
3. [Display decision](#3-display-decision)
4. [Simplification plan](#4-simplification-plan)
5. [Extensibility: streams](#5-extensibility-streams)
6. [Controls and the robocontrol contract](#6-controls-and-the-robocontrol-contract)
7. [Testing plan](#7-testing-plan)
8. [Implementation steps](#8-implementation-steps)
9. [Non-goals](#9-non-goals)
10. [Network reference](#10-network-reference)

---

## 1. Architecture

One process, one shared state object, and a small set of threads: the main
loop, the MAVLink sender, and one GStreamer pipeline thread per stream.
`gcs_gamepad.py` holds everything.

```
                        ┌──────────────────────────────┐
  gamepad ──pygame──►   │ main thread, 60 Hz           │
                        │  read axes → control math    │
                        │  handle buttons (arm/estop)  │
                        │  write ControllerState       │
                        │  render HUD ─────────────────┼──► terminal (ANSI)
                        └──────────┬───────────────────┘      and/or video overlay
                                   │ state + lock
                        ┌──────────▼───────────────────┐
                        │ MAVLinkSender thread, 64 Hz  │
                        │  heartbeat 1 Hz              │
                        │  RC override 64 Hz           │
                        └──────────┬───────────────────┘
                                   │ udpout:127.0.0.1:14550
                        ┌──────────▼───────────────────┐
                        │ wfb_tx → RF → wfb_rx         │
                        └──────────┬───────────────────┘
                                   │ UDP 14550
                        ┌──────────▼───────────────────┐
                        │ robocontrol (Raspberry Pi)   │
                        │  ch1 steer, ch3 throttle     │
                        │  slew limit + 500 ms watchdog│
                        └──────────┬───────────────────┘
                                   │ I2C
                              PCA9685 → servo + ESC

  RF video ──wfb_rx──► udp :5600 (H264 RTP)
                        │
              ┌─────────▼──────────────────────────┐
              │ VideoManager thread (GStreamer)    │
              │  rtph264depay → h264parse → tee    │
              │    ├─ decode → videosink           │
              │    └─ matroskamux → file           │
              │  (target: scale + textoverlay HUD, │
              │   recording only with --record)    │
              └────────────────────────────────────┘
```

Each `STREAMS` entry or `--stream` flag gets its own pipeline thread. An audio
stream replaces the video chain with `rtpopusdepay ! opusparse ! opusdec !
audioconvert ! audioresample ! autoaudiosink` and opens no window. The diagram
above shows the default FPV stream.

Threads:

| Thread | Rate | Responsibility |
|--------|------|----------------|
| main | 60 Hz | pygame events, axis sampling, control math, HUD redraw |
| `MAVLinkSender` | 64 Hz | heartbeat, RC override, failsafe |
| `VideoManager` | event driven | one GStreamer pipeline and its bus, one per stream |

Shared state lives in `ControllerState` (steering µs, throttle µs, armed,
estop, last input timestamp, one `threading.RLock` — reentrant so the signal
handler in `shutdown()` cannot deadlock against the main loop holding the
lock, exclusive across threads as before). The main thread writes it,
the sender reads a snapshot, the HUD reads a snapshot. The HUD redraws at
10 Hz (`HUD_INTERVAL = 0.1`).

Integration points with WFB-NG are two UDP sockets and nothing else:

- Control out: `udpout:127.0.0.1:14550` (pymavlink sends; the GS wfb-ng
  `[gs_mavlink]` proxy listens there and its `wfb_tx` child transmits).
  `udp:` would bind a listener that WFB-NG never writes to, so the `udpout:`
  form is mandatory.
- Video in: `udpsrc port=5600` on all interfaces, H264 RTP payload 96, as
  produced by `wfb_rx -p 0` style relay processes.

No state is exchanged with WFB-NG beyond those sockets. The relay can be
restarted underneath the GCS without restarting the GCS.

---

## 2. Defects to fix

Ordered by operator risk. Every item is fixed in a numbered step from
section 8, except the two review findings at the end of this section.

### P0: can hurt the vehicle or the operator

1. **Axis guards use `>=` on the index.** `js.get_numaxes() >= AXIS_FORWARD`
   (index 4) is true with exactly 4 axes, so `get_axis(4)` raises
   `IndexError` and the main loop dies with the vehicle armed and the last
   RC override still latched in the sender. Compare `numaxes > index`
   instead, or clamp to a safe neutral when an axis is missing. (Step 3)
2. **Sender death is silent.** `MAVLinkSender.connect()` raises inside
   `run()`, the thread dies, and nothing tells the operator. The vehicle
   keeps the last override until robocontrol's 500 ms watchdog fires. Catch
   the failure, keep retrying with backoff, expose `link_state` in the HUD.
   (Step 4)
3. **Stop ordering can re-assert stale sticks.** `stop()` sets the stop flag
   and sends neutral while the sender thread may still be mid-loop, so a
   final armed override can follow the neutral. Set the flag, join, then
   send neutral last. (Step 4)
4. **HUD legend names the wrong buttons.** The legend says "START/Options →
   Arm, BACK/Share → Disarm"; the code arms on button 7 and disarms on
   button 6 (shoulder bumpers). An operator following the screen cannot arm.
   Generate the legend from the same constants the dispatch uses. (Step 3)
5. **Wall-clock timers.** `time.time()` drives the input watchdog and the
   heartbeat. An NTP step or manual clock change can freeze or disable the
   failsafe. Use `time.monotonic()`. (Step 4)

### P1: broken features

6. **`bus.timed_pop_wait(...)` does not exist.** The real methods are
   `timed_pop` and `timed_pop_filtered`. The video thread raises
   `AttributeError` right after `set_state(PLAYING)`, so bus errors and EOS
   are never handled. (Step 1)
7. **`pipeline.set_state(Gst.State.FLUSHING)` is invalid** in cleanup. Go to
   `NULL` and drain. (Step 1)
8. **Recording indicator is dead code.** `render_hud` is called without
   `video_mgr`, so the recording line never renders. (Step 3, and made
   meaningful by the opt-in recording in step 2)
9. **Recording by default.** Recording starts on every launch, into a
   hardcoded absolute path (`/home/brian/workspace/basetation/recordings`)
   that is not in `.gitignore`, so the disk fills on long sessions and git
   shows noise. Make it opt-in with a relative default. (Step 2)
10. **`--no-arm` is a double negative** with three separate meanings: skip the
    arm gate, skip the input watchdog, show "ARMED" in the HUD. Rename to
    `--bench` and document the three effects in one place. (Step 5)

### P2: dead weight and misinformation

11. Dead code: `pipeline.get_by_name('autovideosink')` (the pipeline has no
    `name=`, so this is always `None`), unused `GstVideo` import, unused
    `__version__`, `time.sleep(0.1)` in the bus loop, `pygame.event.pump()`
    called right after `pygame.event.get()` (which already pumps).
    (Step 1)
12. Comment says "RC override at 20 Hz" while `RC_SEND_INTERVAL` is 1/64.
    (Step 1)
13. HUD redraw uses a printed block of 20 blank lines plus a cursor-up count.
    Clearing the screen once and redrawing from home is shorter and cannot
    desync. (Step 10)

### Review findings (fixed after the implementation)

14. **SIGINT while the main loop holds the state lock deadlocked the
    shutdown.** Python runs signal handlers on the main thread; if `tick()`
    or `hud_rows()` held `state.lock` when Ctrl+C landed, `shutdown()`'s
    call to `safe_neutral()` on that same thread waited forever.
    `ControllerState.lock` is now a `threading.RLock`: reentrant on one
    thread (so the handler gets in), exclusive across threads (the sender
    still blocks).
15. **A missing GStreamer runtime killed `main()` with a traceback.**
    `VideoManager.start()` called `Gst.init()` outside its guarded block, so
    gi present but libgstreamer absent raised instead of falling back to the
    terminal HUD. Init and `parse_launch` now share one try block and the
    stream stays disabled either way.

---

## 3. Display decision

**Decision: one fullscreen GStreamer video window with the HUD burned in by
`textoverlay`. Drop the GTK4/GstGL unified window.**

What the panel needs: video visible and correctly proportioned, HUD readable
at about 323 ppi, no window management of the operator's part.

Why the old plan loses:

- The old plan put HUD drawing in a GTK4 widget over a `gtkglsink`, which
  needs `gtk4`, `gstreamer1.0-gl`, a Cairo overlay, a second event loop, and
  window handle plumbing between GTK and GStreamer. None of it exists today.
- Nothing in that plan can be tested without a display, so its bugs would
  only surface on the panel.
- Frame-copy designs (appsink to numpy to pygame or OpenCV) decode every frame
  to RGB in Python, then upload it again. That costs CPU on a tablet-class
  GCS and adds latency to the video an operator is driving from.

Why `textoverlay` wins: the HUD is text (status, two bars, link state,
recording state). One GStreamer element draws Pango-marked text into the
video stream, so the result is a single window with no compositor, no extra
dependency, and no frame copying. The HUD string is produced by a pure
function, which makes it testable in CI. If richer graphics are ever needed,
`cairooverlay` replaces `textoverlay` without changing window management.

Target video chain:

```
udpsrc port=5600 caps='application/x-rtp, media=video, encoding-name=H264, payload=96'
  ! rtpjitterbuffer latency=50
  ! rtph264depay ! h264parse
  ! tee name=t                                        # only when recording
  t. ! queue leaky=downstream ! avdec_h264 ! videoconvert
     ! videoscale add-borders=true ! video/x-raw,width=1920,height=1200
     ! textoverlay name=hud markup=true font-desc="Sans 30" shaded-background=true
        halignment=left valignment=bottom xpad=24 ypad=16
     ! videoconvert ! autovideosink sync=false
  t. ! queue ! matroskamux ! filesink location=<record path>
```

Quote the caps value: `gst_parse_launch` splits properties on whitespace, and
the caps string contains spaces after commas. Skip the `tee` entirely when
`record_path` is None, so the single-branch pipeline has no queue or muxer.

Details that matter:

- `videoscale add-borders=true` letterboxes whatever resolution WFB-NG
  delivers into 1920x1200 and keeps aspect ratio. 1080p becomes 1920x1080
  with 60 px bars; 720p becomes 1920x1080 equivalent scaled, not stretched.
- The display branch queue is leaky so a slow sink cannot grow latency
  without bound. Start with `leaky=downstream`; if you see decode artefacts
  when the link drops packets, try `leaky=upstream` (drops before decode) and
  measure on the panel.
- Overlay comes after scaling so font sizes are in panel pixels.
- `markup=true` turns on Pango markup, which is where HUD colours and the
  per-line size change come from. Every value the HUD interpolates must be
  escaped before it reaches the markup string.
- `font-desc="Sans 30"` with `shaded-background=true`. Pango sizes are points:
  at its default 96 DPI that is a 40 px em box, roughly 30 px cap height,
  about 2.4 mm on a 323 ppi panel. The status line uses Pango
  `<span size="x-large">` to stand out. Do not go below 26 pt.
- `--fullscreen` is a parse-time choice, not a runtime property lookup.
  `autovideosink` is a bin and has no `fullscreen` property (the property
  lives on its child `xvimagesink`/`glimagesink`), so `build_pipeline` emits
  `xvimagesink name=vsink fullscreen=true sync=false` when `fullscreen=True`
  and `autovideosink sync=false` otherwise. If `xvimagesink` is unavailable
  the pipeline fails to parse and video falls back to the terminal HUD; the
  panel can also be handled by a kiosk window manager rule, documented in
  README, without adding a window-manager library.
- HUD updates are `overlay.set_property("text", markup)` at 10 Hz from the
  main loop. Property writes are thread-safe, so the video thread only runs
  the bus watch.

The terminal HUD stays as a fallback for `--no-video`, missing GStreamer
bindings, or a bench session. Both outputs render the same rows, produced
once by `hud_rows()`.

---

## 4. Simplification plan

Delete:

- `docs/ui-design.md` (already deleted; absorbed here).
- All GTK4, `cairooverlay`, unified-window and frame-copy plans.
- The `pipeline.get_by_name('autovideosink')` call on an unnamed element,
  `GstVideo`, `__version__`, bus-loop `sleep`, redundant
  `pygame.event.pump()`, `Gst.State.FLUSHING`. A named `hud` lookup stays.
- The always-on `tee`/recording branch; it becomes conditional on `--record`.
- The 20-blank-line print and cursor-count redraw.
- Duplicate neutralisation code in estop, disarm and the watchdog: one
  `neutralize(state)` helper.

Merge:

- One HUD source (`hud_rows()`) with two renderers (`render_ansi`,
  `render_pango`), replacing the current hardcoded ANSI block.
- One axis/button table (`AXES`, `BUTTONS`) feeding both dispatch and the
  legend.
- One pipeline builder (`build_stream_pipeline()`) used by every stream,
  replacing the inline f-string.
- One shutdown path used by SIGINT, SIGTERM, `pygame.QUIT`, and video failure.

Target file structure (single module, no package):

```
gcs_gamepad.py       # ~500 lines: constants, control math, HUD rows,
                     # stream builder, threads, CLI, main loop
tests/support.py     # dependency stubs, FakeClock, FakeMav, stdout capture
tests/test_controls.py  # deadzone/expo/trigger math, hud_rows()
tests/test_sender.py    # MAVLinkSender cadence, estop, watchdog, link-down
tests/test_app.py       # pipeline builder, VideoManager, tick() dispatch,
                        # calibration, CLI parsing
docs/design.md
```

Splitting the module into a package buys nothing at this size: there is one
entry point, one operator, and no import surface for other projects. Keep it
one file. (After steps 10–13 — streams, HUD rows, CLI — the file is about
1100 lines; the single module still reads top to bottom in the order above.)

CLI surface after the work:

```
--host HOST          vehicle/relay address (default 127.0.0.1)
--port PORT          MAVLink UDP port (default 14550)
--no-video           FPV window off (default on when GStreamer present)
--fullscreen         ask the video sink to go fullscreen
--record [DIR]       record the FPV stream to DIR (default ./recordings)
--bench              sticks live immediately, arm gate and input watchdog off
--calibrate          print live axis/button values and exit
--stream SPEC        add or override a stream (see section 5)
```

`--no-arm` is replaced by `--bench`; nothing else is removed.

Flag interactions, resolved in favour of doing nothing surprising:

- `--no-video` disables every video sink, including `--stream ...:display`
  branches; audio streams still play. `--fullscreen` then has no effect.
- `--record` applies to the default FPV stream only. With `--no-video` it is
  ignored with a one-line warning rather than silently recording nothing.
- `--stream` may be repeated to add several streams; a spec whose name
  already exists replaces that entry in `STREAMS`.
- `--calibrate` short-circuits before any socket, thread or video pipeline
  is created.

---

## 5. Extensibility: streams

Every input is a stream: a UDP port, a codec, and a direction. One table
drives pipeline construction. A permanent stream is one `STREAMS` entry; an
ad-hoc stream is one repeated `--stream` flag. Neither needs new code.

```python
Codec = namedtuple("Codec", "caps depay parse decoder")
StreamSpec = namedtuple("StreamSpec", "name port codec kind display")

CODECS = {
    "h264": Codec(caps="application/x-rtp, media=video, encoding-name=H264, payload=96",
                  depay="rtph264depay", parse="h264parse", decoder="avdec_h264"),
    "h265": Codec(caps="application/x-rtp, media=video, encoding-name=H265, payload=98",
                  depay="rtph265depay", parse="h265parse", decoder="avdec_h265"),
    "opus": Codec(caps="application/x-rtp, media=audio, encoding-name=OPUS, payload=97",
                  depay="rtpopusdepay", parse="opusparse", decoder="opusdec"),
}

STREAMS = {
    "fpv": StreamSpec("fpv", 5600, "h264", "video", display=True),
}
```

Builder contract:

```python
def build_pipeline(port, codec, kind="video", *, record_path=None,
                   panel_size=(1920, 1200), hud=False,
                   fullscreen=False) -> str

def build_stream_pipeline(spec, **opts) -> str   # resolves CODECS[spec.codec]
```

`build_pipeline` does the string work; `build_stream_pipeline` looks up the
codec and forwards. Step 2 adds `build_pipeline` with the one hardcoded
stream; step 12 adds the table and the wrapper.

- Emits `udpsrc port=<port> caps=<caps> ! rtpjitterbuffer latency=50 !
  <depay> ! <parse>`, with the caps value quoted.
- Video with `display=True`: decode, `videoconvert`, letterbox to
  `panel_size`, optional `textoverlay name=hud`, `autovideosink sync=false`.
- Audio: `<decoder> ! audioconvert ! audioresample ! autoaudiosink`.
- `record_path`: adds the `tee` and a `matroskamux ! filesink` branch.
- One `GstPipeline` object per stream, each with its own thread and bus watch.

Adding audio, in full:

```bash
python3 gcs_gamepad.py --stream audio:5601:opus:audio
```

That builds exactly:

```
udpsrc port=5601 caps='application/x-rtp, media=audio, encoding-name=OPUS, payload=97'
  ! rtpjitterbuffer latency=50 ! rtpopusdepay ! opusparse
  ! opusdec ! audioconvert ! audioresample ! autoaudiosink
```

`autoaudiosink` keeps its default clock sync, because the sound card paces
playback. The audio branch ignores `display`, `hud`, `fullscreen` and
`panel_size`: an audio stream never gets a `textoverlay`, a `videoscale`, a
`fakesink` or a video sink.

Adding a second camera shown in its own window:

```bash
python3 gcs_gamepad.py --stream rear:5602:h264:video:display
```

The `:display` flag governs video only. A video stream with it is decoded and
shown; without it the stream is still constructed but its packets are dropped,
which keeps the port visibly in use while you debug WFB-NG. An audio stream
(`kind="audio"`) always decodes and plays through `autoaudiosink`; it does not
take `:display`. Decoding three 1080p streams on a tablet-class GCS will
stutter, so leave backup cameras undecoded unless you need them. Recording
additional streams is not exposed by the CLI (section 4); `--record` is for
the FPV feed. An undecoded, unrecorded stream costs one `udpsrc` and a depay,
which is acceptable.

WFB-NG side: the vehicle encodes Opus and sends RTP payload 97 to UDP 5601
through `wfb_tx`, and `wfb_rx` forwards that port like the video port. The GCS
needs no change beyond the `--stream` argument. Keep the default table to the
one video stream so a bare `python3 gcs_gamepad.py` behaves as today.

---

## 6. Controls and the robocontrol contract

### Mapping

| Input | Output | Transform |
|-------|--------|-----------|
| Left stick X (axis 0) | CH1 steering | deadzone 0.08, expo 0.5, 1000..2000 µs |
| Right trigger (axis 4) | CH3 forward | `(raw + 1) / 2`, expo 0.5, above 1500 |
| Left trigger (axis 5) | CH3 reverse | `(raw + 1) / 2`, expo 0.5, below 1500 |
| Button 7 (right shoulder) | arm | sets armed, clears estop |
| Button 6 (left shoulder) | disarm | disarms, neutral sticks |
| Button 1 (B) | emergency stop | disarms, latches estop, neutral sticks |

Steering curve: `expo * v^3 + (1 - expo) * v` with expo 0.5. At half stick the
demand is 31% of travel, so small corrections near centre stay gentle while
full lock is still reachable. Triggers are summed as `forward - reverse`, so
holding both gives neutral.

### Send rate

64 Hz (`RC_SEND_INTERVAL = 0.015625`). This is the right number and should
not drift: robocontrol slews **per received message**, so the send rate is
part of the vehicle's rate limit. Steering `max_step=25` at 64 Hz gives about
1600 counts/s (full lock in ~190 ms). Throttle `max_step=10` at 64 Hz gives
about 640 counts/s (neutral to full in ~625 ms). Raising the GCS rate to
100 Hz would speed both up by 1.5x without any robocontrol change. If you
change the rate, retune `max_step` in `robocontrol/config.toml` by the same
factor.

### No GCS-side smoothing

Do not add ramping, slew, or low-pass filtering on the GCS. robocontrol
already rate limits every channel, and stacking a second filter makes the
vehicle feel laggy and hides link problems. The GCS does exactly four things:

1. Sample the stick.
2. Apply deadzone and expo (shape only, no time constant).
3. Clamp to 1000..2000 µs.
4. Send at 64 Hz on a monotonic deadline.

Smoothness comes from the 64 Hz stream being dense enough that robocontrol's
slew limiter always has fresh targets, plus expo keeping small inputs small.

### Watchdogs and failsafes

| Layer | Trigger | Action |
|-------|---------|--------|
| GCS input watchdog | armed, no stick input for 0.5 s | send 1500/1500 |
| GCS state | disarmed or estop | send 1500/1500 |
| GCS stop | SIGINT, SIGTERM, quit | join sender, send 1500/1500 last |
| robocontrol | no MAVLink for 500 ms | slew to configured neutral and latch |

With `--bench` the GCS input watchdog is off (operator accepted the risk on a
bench); robocontrol's watchdog still protects the hardware.

### robocontrol contract (verified against `/home/brian/workspace/robocontrol`)

| Item | Value |
|------|-------|
| Transport | MAVLink v2 over UDP |
| Framing | robocontrol parses v2 only (`mavlink::read_v2_msg`). pymavlink defaults to v2; do not pass `force_mavlink1` |
| GCS destination | `udpout:127.0.0.1:14550` (must be `udpout:`, not `udp:`) |
| Message | `RC_CHANNELS_OVERRIDE`, `target_system=0`, `target_component=0` |
| CH1 | steering, 1000..2000 µs, 1500 centre |
| CH3 | throttle, 1000..2000 µs, 1500 neutral/brake |
| CH2, CH4..CH8 | any value; robocontrol maps none of them, so send `0` |
| Neutral encoding | `1500` on ch1/ch3. robocontrol maps `0` and `65535` to configured neutral, but send `1500` so the GCS HUD and the vehicle agree |
| Rate | 64 Hz, robocontrol reads with a 50 ms socket timeout |
| Slew | per channel, per message: steer `max_step=25`, throttle `max_step=10` |
| Watchdog | 500 ms without a MAVLink message, then slewed neutral, latched |
| Heartbeat | GCS sends `HEARTBEAT` at 1 Hz; robocontrol ignores it |

Two consequences worth writing down:

- Neutral is `1500` on CH1 and CH3. robocontrol also treats `0` and `65535`
  as neutral (`pwm::mavlink_raw_to_pwm`), but relying on that couples the GCS
  to one implementation and hides the real value from the HUD. Send `1500`.
- robocontrol sends nothing back, so the GCS cannot detect a dead RF link
  from telemetry. Link state is therefore derived from local send errors,
  and the HUD reports "no telemetry" rather than pretending the link is fine.
  A 1 Hz heartbeat or `STATUSTEXT` from robocontrol would close that gap; it
  is a small change in the sibling repo, listed as a follow-up, not a
  basetation change.

### Axis range sanity check

Triggers are assumed to report -1 (released) to +1 (pressed), which is what
SDL2/pygame does. A driver that reports 0..1 would map "released" to half
throttle, which is dangerous. At startup, read both triggers with the pad at
rest and warn if either reads above 0.3 after normalisation; the operator
should run `--calibrate` if that fires. This is three lines and prevents the
worst failure mode of the whole system.

---

## 7. Testing plan

Constraints: CI has no gamepad, no `gi`, no `pymavlink`, and no display. The
current suite already registers `MagicMock`s in `sys.modules` for missing
dependencies, so the module imports anywhere. Keep that pattern and move it
into `tests/support.py`; every test file imports it first.

Design for testability, not mocks everywhere:

- `MAVLinkSender` gets a `tick(now)` method holding one loop iteration, and
  `run()` calls it on a monotonic deadline. Tests call `tick()` with a fake
  clock and a fake `mav` object, so cadence and failsafes are exact and
  instant.
- Main-loop body moves to `tick(events, js, state, ...)`, so button dispatch
  is a unit test with synthetic pygame events.
- `build_stream_pipeline()` returns a string, so pipeline structure is
  asserted without GStreamer.
- `hud_rows()` returns `[(text, style)]`, so HUD content is asserted without
  a terminal.
- Calibration loop splits into `format_calibration_line(axes, buttons)`,
  which is a pure function.
- Argument parsing splits into `parse_args(argv=None)`, so CLI tests pass a
  list and never enter `main()`'s loop. With `pygame` stubbed as a
  `MagicMock`, `main()` is not safely runnable in CI: joystick calls and
  time comparisons receive `MagicMock`s.
- `VideoManager.__init__` only stores configuration; `start()` creates the
  pipeline and thread, and `handle_bus_message(msg)` handles one bus
  message. Tests call those directly with a fake pipeline and a fake bus,
  so no thread is started and no real `gi` is needed.

Test matrix:

| Area | Cases | File |
|------|-------|------|
| Deadzone | inside → 0, sign preserved, 1.0 → 1.0, rescale endpoints | `test_controls.py` |
| Expo | identity when 0, cubic when 1, 0/1/±1 fixed points, monotonic | `test_controls.py` |
| `axis_to_mav` | centre exactly 1500, ±1 → 2000/1000, clamping, missing-axis fallback | `test_controls.py` |
| `trigger_to_mav` | fwd only, rev only, both → 1500, expo ordering | `test_controls.py` |
| Trigger range sanity | 0..1 driver warned, -1..1 driver silent | `test_controls.py` |
| `hud_rows` | armed/disarmed/estop text, µs values, legend matches `BUTTONS`, recording line only when enabled | `test_controls.py` |
| Renderers | `render_ansi` emits colours; `render_pango` escapes markup | `test_controls.py` |
| Sender connect | failure sets `link_state="down"` and does not kill the thread | `test_sender.py` |
| Sender cadence | N ticks over T seconds sends exactly N RC overrides | `test_sender.py` |
| Sender heartbeat | one per 1.0 s of fake time | `test_sender.py` |
| Sender estop/disarm | always 1500/1500 regardless of state | `test_sender.py` |
| Sender watchdog | armed, no input 0.6 s → neutral; input at 0.4 s → live | `test_sender.py` |
| Sender `--bench` | watchdog disabled, sticks live | `test_sender.py` |
| Sender stop | joined before final neutral, exactly one neutral after stop | `test_sender.py` |
| Sender link recovery | send raises, then succeeds → state returns to "up" | `test_sender.py` |
| Pipeline builder | video caps/depay/parse, letterbox caps, overlay present only when `hud=True`, record branch only with a path, audio chain for opus, port substitution | `test_app.py` |
| VideoManager | no GStreamer → disabled, no crash; mocked `Gst` → `parse_launch` called with built string, PLAYING then NULL on stop, bus ERROR stops cleanly | `test_app.py` |
| `tick()` dispatch | JOYBUTTONDOWN 7 arms, 6 disarms, 1 estops; axes update state; estop latches | `test_app.py` |
| CLI | defaults, `--bench`, `--no-video`, `--record` path, `--stream` override, `--calibrate` short circuit | `test_app.py` |
| Calibration | line formatting highlights active axis, no crash on zero axes | `test_app.py` |

Run: `python3 -m unittest discover -s tests -v`. Target: every public function
covered, no test requires hardware, whole suite under one second.

Manual bench checks that stay manual (documented in README, not CI):

```bash
# local H264 RTP feed, stands in for wfb_rx
gst-launch-1.0 videotestsrc is-live=true ! "video/x-raw,width=1280,height=720" \
  ! x264enc tune=zerolatency ! rtph264pay pt=96 config-interval=1 \
  ! udpsink host=127.0.0.1 port=5600

# audio stream check
gst-launch-1.0 audiotestsrc is-live=true ! opusenc ! rtpopuspay pt=97 \
  ! udpsink host=127.0.0.1 port=5601
```

Run the app with `--stream audio:5601:opus:audio` and expect the tone on the
GCS audio device. Run it without the flag and expect one video window and no
audio sink.

---

## 8. Implementation steps

Thirteen steps, four phases. All 13 are implemented on branch
`simplify-and-integrate` (commits `a0e0ae9`…`b6d0018`, plus post-review
fixes); this section is kept as the record of the intended order and of
what each step was verified against.
Each ends in a green test run and a commit.
Verification command unless stated otherwise:

```bash
python3 -m unittest discover -s tests -v
```

### Phase 1: repair and simplify the runtime

**Step 1. Delete dead code and fix the broken GStreamer calls**
Files: `gcs_gamepad.py`.
Remove `__version__`, the `GstVideo` import, `pipeline.get_by_name(...)`,
`time.sleep(0.1)` in the bus loop, the redundant `pygame.event.pump()`, and
the stale "20 Hz" comment. Replace `bus.timed_pop_wait(...)` with
`bus.timed_pop_filtered(50 * Gst.MSECOND, ERROR | EOS)` in a loop, and
replace `set_state(FLUSHING)` with a straight `set_state(NULL)` after the
loop. Put one message's handling in `handle_bus_message(msg)` so step 9 can
test ERROR/EOS synchronously without a live thread.
Verify: tests pass; `python3 -m py_compile gcs_gamepad.py`;
`grep -n "timed_pop_wait\|FLUSHING\|GstVideo" gcs_gamepad.py` returns
nothing. `get_by_name` is removed only for the *unnamed* autovideosink
lookup; looking up the named `hud` element in step 10 is intentional.
Expected: video thread survives startup, terminal is quiet during playback.

**Step 2. Make the video pipeline a pure builder; recording opt-in**
Files: `gcs_gamepad.py`, `.gitignore`.
Add `build_pipeline(port, codec, kind="video", *, record_path=None,
panel_size=(1920, 1200), hud=False, fullscreen=False) -> str` (section 5). The
`tee` and `matroskamux ! filesink` branch appears only when `record_path` is
not None. Default recording directory becomes `recordings/` under the working
directory; add `recordings/` to `.gitignore`. `VideoManager.__init__` takes
and stores `record_path`, `fullscreen` and the stream options; `start()` builds
the pipeline string, calls `parse_launch` and starts the thread (section 7).
Add the `--no-video` flag here (VideoManager starts disabled; the terminal
HUD keeps running) and the `--record [DIR]` flag.
Verify: tests pass; add `test_pipeline_builder_*` cases in this step if
easier (they are listed for step 9, either order is fine). Recording to
`/tmp/rec` and confirming one `.mkv` appears is a manual check — it needs
GStreamer and a video feed, neither available in CI.
Expected: no recording unless asked, no absolute paths in the source.

**Step 3. Fix axis guards, one mapping table, HUD gets real arguments**
Files: `gcs_gamepad.py`.
Replace the `get_numaxes() >= index` checks with a helper
`axis_or(js, index, default)` that returns `js.get_axis(index)` when
`js.get_numaxes() > index` else `default` (0.0 for steering, -1.0 for
triggers). Add `BUTTONS = {"arm": (7, "R1"), "disarm": (6, "L1"),
"estop": (1, "B")}` and `AXES = {"steer": 0, "forward": 4, "reverse": 5}`;
dispatch and the HUD legend both read these. Pass `video_mgr` into
`render_hud` from the main loop. Add the startup trigger range check from
section 6 after joystick init.
Verify: tests pass; add a test with a stub joystick reporting 4 axes and
assert no exception and neutral output.
Expected: pads with fewer axes run; legend cannot disagree with the code.

**Step 4. Harden `MAVLinkSender`**
Files: `gcs_gamepad.py`.
Use `time.monotonic()` throughout. Split one loop iteration into
`tick(now)`; `run()` holds the deadline loop
(`next_send += RC_SEND_INTERVAL; sleep(max(0, next_send - monotonic()))`).
`connect()` catches exceptions, sets `self.link_state = "down"`, and `run()`
retries every 1 s. That fixed retry replaces the backoff sketched in section 2:
one timer is enough here and keeps the state machine small. Nothing can be
sent until a socket exists, so the retry loop logs the failure and keeps
trying. Any send exception sets
`link_state="down"`; a successful send sets it back to `"up"`. `stop()` sets
the flag, joins with timeout, then sends one neutral override and closes.
Verify: tests pass. The live retry check (`python3 gcs_gamepad.py --bench
--no-video --host 127.0.0.250`, no receiver, repeated retry lines, no
traceback, clean Ctrl+C) is manual — it needs pygame and pymavlink.
Expected: sender never dies silently, failsafe uses a monotonic clock.

**Step 5. Extract the main loop, unify shutdown, rename `--no-arm`**
Files: `gcs_gamepad.py`.
Move the body of `while True:` into `tick(events, js, state, video_mgr,
hud_ctx)`, where `hud_ctx` is a dict of gamepad name, connection string and
flags. Split argument parsing into `parse_args(argv=None)` returning the
namespace; `main()` calls it, then does wiring, the clock, and the loop.
Tests call `parse_args([...])` directly and never enter the loop.
One `shutdown(reason)` used by SIGINT, SIGTERM, `pygame.QUIT` and video
failure: neutralize, `sender.stop()`, `video.stop()`, `pygame.quit()`. Rename
`--no-arm` to `--bench` (semantics: armed at start, input watchdog off).
Verify: tests pass; `python3 gcs_gamepad.py --help` lists the flags from
section 4 (headless-safe: argparse runs before the dependency check).
Ctrl+C, window close and SIGTERM all exiting 0 is a manual check — it needs
pygame and a joystick.
Expected: one code path for shutdown, flags match the docs.

### Phase 2: tests

**Step 6. Test support module and move the existing suite**
Files: create `tests/support.py`; split `tests/test_gcs_gamepad.py` into
`tests/test_controls.py`, `tests/test_sender.py`, `tests/test_app.py`.
`support.py` holds the `sys.modules` stub block, `FakeClock`
(`now`, `advance(dt)`), `FakeMav` (records sends, optionally raises on the
Nth call), and the `_Stdout` capture class. Every test file starts with
`from support import *` (or explicit imports) and `import gcs_gamepad as mod`
after the stubs.
Verify: `python3 -m unittest discover -s tests -v` runs the same 14 tests,
all passing.
Expected: identical coverage, one place to change dependency stubs.

**Step 7. Control-math tests**
Files: `tests/test_controls.py`.
Add the cases from the section 7 table for deadzone, expo, `axis_to_mav`,
`trigger_to_mav`, and the trigger range sanity check. HUD cases live in
step 10 with the code they test.
Verify: `python3 -m unittest tests.test_controls -v` passes; the suite
reports more than 25 tests.
Expected: every branch of the mapping math pinned, including 1500 neutrality
and the 1000/2000 clamps.

**Step 8. Sender tests**
Files: `tests/test_sender.py`.
Drive `tick()` with `FakeClock` and `FakeMav`: cadence (64 ticks in 1.0 s),
heartbeat (1 per second), estop/disarm neutral, watchdog at 0.6 s, bench mode,
link-down on exception, recovery, and stop ordering (neutral is the last
message).
Verify: `python3 -m unittest tests.test_sender -v` passes.
Expected: failsafe behavior proven without a socket.

**Step 9. Pipeline, VideoManager, dispatch, calibration tests**
Files: `tests/test_app.py`.
Assert built pipeline strings for video/audio/record/overlay/fullscreen
variants; with `Gst` stubbed, call `VideoManager.start()` and `stop()` to
check `parse_launch` input, PLAYING on start and NULL on stop, and call
`handle_bus_message()` directly with a fake ERROR message to check it stops
without raising; call `tick()` with synthetic `pygame.event` objects for
buttons 7/6/1 and axis values; call `parse_args([...])` for defaults,
`--bench`, `--no-video`, `--record`, `--stream` (including repeated flags)
and `--calibrate`; test `format_calibration_line`.
Verify: `python3 -m unittest discover -s tests -v` passes; optionally
`python3 -m coverage run -m unittest discover -s tests && python3 -m coverage report`.
Expected: VideoManager, sender, dispatch and calibration no longer untested.

### Phase 3: display and UX

**Step 10. HUD rows and the video overlay**
Files: `gcs_gamepad.py`, `tests/test_controls.py`.
Write the tests first: `hud_rows(state, ctx, link, rec) -> list[tuple[str,
str]]` content, and `render_ansi`/`render_pango` markup escaping. Implement
those, then drop the hardcoded ANSI block. `hud_rows` returns two or three
rows: status plus both channel bars, a link/video/recording line, and a key
legend while disarmed. `render_pango` escapes `<`, `>`, `&` before adding
spans. The main loop updates the overlay at 10 Hz (`video_mgr.set_hud(pango)`)
and the terminal at 10 Hz with `\033[2J\033[H` then the rows.
Verify: tests pass. The live `videotestsrc` check from section 7 (HUD text
visible over video, refreshing as the stick moves) is manual — it needs a
display and a gamepad.
Expected: one window shows video plus status; terminal fallback shows the
same content.

**Step 11. Fit the 7" panel and fullscreen**
Files: `gcs_gamepad.py`, `README.md`.
Add `PANEL_SIZE = (1920, 1200)` and `HUD_FONT = "Sans 30"`. Add
`--fullscreen`, applied at pipeline-parse time by emitting
`xvimagesink name=vsink fullscreen=true` instead of `autovideosink` when the
flag is set (section 3); do not look the property up on the
`autovideosink` bin, which does not expose it. Confirm letterboxing for
1280x720 and 1920x1080 inputs.
Verify: tests pass; on the panel, run with `--fullscreen` and confirm video
fills the 1920x1200 display with no distortion, HUD text readable from arm's
length, window close still shuts down cleanly.
Expected: usable display at the target resolution with no window management.

### Phase 4: extensibility

**Step 12. Streams table and `--stream`**
Files: `gcs_gamepad.py`, `tests/test_app.py`.
Add `Codec`, `StreamSpec`, `CODECS`, `STREAMS`, `build_stream_pipeline()` as a
wrapper over `build_pipeline()`, and parse `--stream
name:port:codec:kind[:display]` into the table before building pipelines.
Each stream gets its own `GstPipeline` and thread; only a video stream with the
`:display` flag receives the HUD overlay and the videosink.
Verify: tests pass, including a rejected malformed spec such as
`--stream bogus`. `--stream rear:5602:h264:video:display` with a second local
`videotestsrc` sender opening a second window is a manual check.
Expected: adding a camera is a table entry or one flag.

**Step 13. Audio stream end to end**
Files: `gcs_gamepad.py`, `README.md`, `docs/design.md`.
Confirm the builder emits `rtpopusdepay ! opusparse ! opusdec ! audioconvert !
audioresample ! autoaudiosink` for `kind="audio"`, and that an audio stream
never gets a text overlay or a video sink. Document the WFB-NG transmitter
change and the two `gst-launch-1.0` test commands.
Verify: tests pass; the default `STREAMS` table still has one entry. The
audio test sender from section 7 producing sound, and the default run opening
only the video window, are manual checks.
Expected: audio is a flag, not a code change.

---

## 9. Non-goals

- Telemetry display (battery, GPS, mode) in the HUD. robocontrol sends
  nothing today; it needs a heartbeat first. Revisit after that exists.
- On-screen arm/estop buttons, windowed HUD layout presets, opacity controls.
- GTK4, GstGL, Cairo overlay windows, OpenCV or pygame frame blitting.
- Runtime recording toggle key. Recording starts when you launch with
  `--record`; stopping it means stopping the app.
- GCS-side slew limiting or filtering (see section 6).
- A Python package layout, plugin system, or config file. The stream table
  plus CLI covers the realistic cases.

---

## 10. Network reference

Local sockets the GCS app itself sees:

| Purpose | Direction | Address | Notes |
|---------|-----------|---------|-------|
| MAVLink control | GCS → vehicle | `udpout:127.0.0.1:14550` | must be `udpout:` |
| FPV video | vehicle → GCS | `udp:0.0.0.0:5600` | H264 RTP, payload 96 |
| Audio (optional) | vehicle → GCS | `udp:0.0.0.0:5601` | Opus RTP, payload 97 |
| Second camera (optional) | vehicle → GCS | `udp:0.0.0.0:5602` | H264 RTP, payload 96 |

### Radio-port and peer contract (WFB-NG)

The definitive radio-port and local-peer contract for the link. Radio-port
assignments and peer values are taken from the wheeli-ng reference configs
`configs/wifibroadcast-drone.cfg` and `configs/wifibroadcast-gs.cfg`
(branch `fix/wfb-reference-config`); downlink streams use 0..127, uplink
streams 128..255.

| Stream | Direction | Radio port | GS local peer (`[gs_*]`) | Rover local peer (`[drone_*]`) | Payload |
|--------|-----------|------------|--------------------------|--------------------------------|---------|
| video | rover → GCS | `0x00` | `connect://127.0.0.1:5600` (delivers to `gcs_gamepad.py` `udpsrc :5600`) | `listen://0.0.0.0:5602` (from `elp-camera.service`) | H264 RTP pt=96 |
| mavlink (one two-way stream) | rover → GCS telemetry / GCS → rover control | `0x10` down / `0x90` up | `listen://0.0.0.0:14550` (must bind the port `gcs_gamepad.py` sends to; upstream default is `connect://` — defect D2) | `connect://127.0.0.1:14550` (delivers to `robocontrol`) | MAVLink v2 |
| tunnel | both | `0x20` down / `0xa0` up | `gs-wfb`, `10.5.0.1/24` | `drone-wfb`, `10.5.0.2/24` | IP |
| audio_up (drone mic) | rover → GCS | `0x40` | `connect://127.0.0.1:5601` (delivers to the basestation audio decoder) | `listen://127.0.0.1:5700` (from `wfb-audio-up.service`) | Opus RTP pt=97 |
| audio_down (ground mic) | GCS → rover | `0xC0` | `listen://127.0.0.1:5701` (ground mic sender feeds this) | `connect://127.0.0.1:5701` (to `wfb-audio-down.service`) | Opus RTP pt=97 |

`wfb-cli` stats/API ports: drone 8002/8102, GS 8003/8103. The two MAVLink
radio ports belong to one two-way `mavlink` stream entry on each side
(`stream_rx: 0x10, stream_tx: 0x90` on the GS, the mirror on the rover).

For step-by-step diagnosis of this link (stream inventory, peers, channels,
keys), use the operational runbook `docs/troubleshooting.md`.

Both directions cross WFB-NG, which presents them as plain local UDP sockets.
The GCS therefore has no WFB-NG dependency: the GS profile (`wifibroadcast@gs`,
running `wfb-server` with its `wfb_tx`/`wfb_rx` children) binds or connects
the local endpoints, and the GCS only sees `127.0.0.1`.

Required GStreamer packages: `gstreamer1.0-plugins-base` (udpsrc,
videoconvert, videoscale, textoverlay via Pango, audioconvert, audioresample,
autoaudiosink, autovideosink, opusdec), `gstreamer1.0-plugins-good`
(rtpjitterbuffer, rtph264depay, rtpopusdepay, matroskamux),
`gstreamer1.0-plugins-bad` (h264parse, h265parse, opusparse),
`gstreamer1.0-libav` (avdec_h264, avdec_h265), and `-ugly` if the receiver
uses x264enc for local tests. Python side: `pygobject` for `gi`, `pygame`,
`pymavlink`.
