# basetation — OpenCode Instructions

## Repo structure

- `gcs_gamepad.py` — the whole implementation. One script: CLI, control math,
  HUD, GStreamer stream pipelines, and three threads (main input loop,
  `MAVLinkSender`, per-stream GStreamer pipeline).
- `tests/` — unittest suite. Runs without a gamepad, GStreamer, or pymavlink:
  `tests/support.py` stubs anything missing in `sys.modules` and holds the
  shared fakes (`FakeJoystick`, `FakeMav`, `FakeClock`, `Stdout`). Test files:
  `test_controls.py` (control math, mapping tables, HUD), `test_sender.py`
  (`MAVLinkSender`), `test_app.py` (pipeline builder, `VideoManager`, `tick()`,
  shutdown, CLI). Run with `python3 -m unittest discover -s tests -v`.
- `docs/design.md` — architecture, defect list, simplification plan,
  extensibility model, control contract, testing plan, numbered implementation
  steps. Read this before changing behavior.
- No build system, no package layout, no config file. Keep it that way.

## Running

```bash
pip install pymavlink pygame pygobject   # pygobject optional (video)
python3 gcs_gamepad.py                   # normal operation
python3 gcs_gamepad.py --calibrate       # print live axis/button values
python3 gcs_gamepad.py --bench           # sticks live immediately (no arm gate)
python3 gcs_gamepad.py --no-video        # terminal HUD only
python3 gcs_gamepad.py --fullscreen      # ask the video sink to go fullscreen
python3 gcs_gamepad.py --record ./rec    # record FPV to ./rec/<timestamp>.mkv
python3 gcs_gamepad.py --host 10.0.0.7 --port 14550
python3 gcs_gamepad.py --stream audio:5601:opus:audio   # extra stream
```

`--bench` replaces the old `--no-arm` flag. It arms at startup, skips the arm
button, and disables the 0.5 s input watchdog. Use it only on a bench.

## Behavior worth knowing

- Control output is MAVLink v2 `RC_CHANNELS_OVERRIDE` to
  `udpout:<host>:<port>`, default `udpout:127.0.0.1:14550`, sent at 64 Hz plus
  a 1 Hz heartbeat. The `udpout:` form is mandatory: `udp:` binds a listener
  that WFB-NG never writes to, so the vehicle receives nothing. robocontrol
  parses MAVLink v2 only, which is pymavlink's default; do not force v1.
- ch1 = steering, ch3 = throttle, both 1000–2000 µs with 1500 as neutral.
  Unused channels (ch2, ch4–ch8) are sent as 0; robocontrol has no outputs
  mapped to them. robocontrol maps 0 and 65535 to its configured neutral, but
  the GCS sends 1500 so the HUD and the vehicle agree.
- Disarmed, estop, and a 0.5 s input timeout all send 1500/1500.
- Video comes from WFB-NG as H264 RTP on UDP 5600 (payload 96). Today it runs
  in its own GStreamer window with a terminal HUD beside it. The target (see
  `docs/design.md`) is one fullscreen window with the HUD burned into the
  video by `textoverlay`, built by `build_stream_pipeline()`; the CLI flags
  listed above (`--no-video`, `--fullscreen`, `--record`, `--stream`,
  `--bench`) land with those steps. The script today accepts `--host`,
  `--port`, `--calibrate`, `--bench`, `--no-video` and `--record`.
- Panels are 1920x1200. Target: video letterboxed to that size with a HUD font
  sized for it (see `docs/design.md` section 3). Today the video window has no
  size or position control.
- The gamepad mapping (axis 0 steer, axes 4/5 triggers, buttons 6/7
  disarm/arm, button 1 estop) is currently constants at the top of the module
  plus hardcoded checks in the loop; the target is one table that also
  generates the on-screen legend. Verify a new pad with `--calibrate`.
- robocontrol (sibling repo, vehicle side) slew-limits each channel per
  received message and has its own 500 ms watchdog. Do not add smoothing on
  the GCS: the send rate is part of the vehicle's rate limit, so changing
  64 Hz changes how fast the vehicle can move.

## Tests

- Every change runs `python3 -m unittest discover -s tests -v`.
- Tests may not require hardware, `gi`, `pygame`, or `pymavlink`: every test
  file imports `tests/support.py` first, which stubs whatever is missing.
- New behavior needs a test in the same commit. If something cannot be tested
  headlessly, say so in `docs/design.md` and add a manual check.

### Tools

Credentials for the Forgejo instance git.wheeli.ca can be found in the parent directory (../credentials.md)
