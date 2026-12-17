# basetation

Ground station for a WFB-NG linked RC vehicle. A gamepad drives the vehicle
over a long-range WiFi broadcast link while the FPV video feed is displayed on
a 7" panel.

## What it does

- Reads a gamepad with pygame and sends MAVLink `RC_CHANNELS_OVERRIDE` at
  64 Hz to the vehicle relay: ch1 steering, ch3 throttle, 1000–2000 µs.
- Shows the H264 FPV feed from WFB-NG, letterboxed to the 7" 1920x1200 panel,
  with a HUD (armed state, stick positions, link and recording status).
- Optionally records the feed to Matroska.

Vehicle side is [robocontrol](https://git.wheeli.ca/brian/robocontrol): a
Raspberry Pi with a PCA9685 that turns ch1/ch3 into servo and ESC pulses with
per-channel slew limiting and a 500 ms watchdog.

## Status

The script accepts `--host`, `--port`, `--calibrate`, `--bench`, `--no-video`,
`--fullscreen`, `--record` and `--stream`. Video is letterboxed to the 1920x1200
panel with the HUD burned in by `textoverlay`; the terminal HUD is the fallback
when video is off or GStreamer is missing. Extra streams, including Opus audio,
are `--stream` flags; the default table is still the one FPV video stream.

## Install

```bash
pip install pymavlink pygame pygobject
```

`pygobject` is needed for the video window; without it the app runs with the
terminal HUD only. GStreamer system packages: `gstreamer1.0-plugins-base`,
`-good`, `-bad` (h264parse/h265parse/opusparse live here), `-libav`, and `-ugly`
if you use x264enc for local tests. Opus audio also needs `rtpopusdepay` and
`rtpjitterbuffer` from `-good`, and `opusdec` from `-base`.

## Run

```bash
python3 gcs_gamepad.py                  # normal operation
python3 gcs_gamepad.py --calibrate      # show live axis/button numbers
python3 gcs_gamepad.py --bench          # sticks live immediately, bench only
python3 gcs_gamepad.py --no-video       # terminal HUD only
python3 gcs_gamepad.py --fullscreen     # fullscreen video window
python3 gcs_gamepad.py --record ./rec   # also write ./rec/<timestamp>.mkv
python3 gcs_gamepad.py --host 10.0.0.7 --port 14550
```

Defaults send control to `udpout:127.0.0.1:14550`, the local port the GS
wfb-ng `[gs_mavlink]` peer binds (`listen://0.0.0.0:14550`) for
`wifibroadcast@gs`.

`--fullscreen` builds the pipeline with `xvimagesink fullscreen=true`.
`autovideosink` is a bin and does not expose the property, so the flag is
resolved when the pipeline is parsed. With `--no-video` it has no effect. If
`xvimagesink` is unavailable, the pipeline fails to parse and the terminal HUD
takes over; use a kiosk window-manager rule for the video window instead.

The feed keeps its aspect ratio: 1280x720 and 1920x1080 inputs both fill the
panel width and leave bars at the top and bottom.

An example user-level systemd unit is in `scripts/systemd/gcs-gamepad.service`;
see `docs/troubleshooting.md` D4 and its install notes.

## Controls

| Input | Action |
|-------|--------|
| Left stick X | Steering (ch1) |
| Right trigger | Throttle forward (ch3) |
| Left trigger | Throttle reverse (ch3) |
| Right shoulder (button 7) | Arm |
| Left shoulder (button 6) | Disarm |
| B / Circle (button 1) | Emergency stop |
| Ctrl+C | Quit (sends neutral first) |

Steering and throttle use an 8% deadzone and a half-cubic expo curve. The GCS
does no smoothing beyond that: robocontrol rate-limits every channel, and a
second filter would only add lag.

Check an unfamiliar gamepad with `--calibrate` before driving. Triggers must
report -1 released to +1 pressed (SDL2 default); the app warns at startup if
they look inverted or offset.

## WFB-NG expectations

For step-by-step diagnosis when the link is down, see
[docs/troubleshooting.md](docs/troubleshooting.md).

| Purpose | Address | Format |
|---------|---------|--------|
| Control out | `udpout:127.0.0.1:14550` | MAVLink v2 |
| FPV video in | `udp:0.0.0.0:5600` | H264 RTP, payload 96 |
| Audio in (optional) | `udp:0.0.0.0:5601` | Opus RTP, payload 97 |
| Second camera (optional) | `udp:0.0.0.0:5602` | H264 RTP, payload 96 |

Run the GS wfb-ng profile (`wifibroadcast@gs`, which starts `wfb-server` and
its `wfb_tx`/`wfb_rx` children); the app only sees local UDP sockets and does
not care how the link is configured. `udpout:` matters: `udp:` would bind a
listener that WFB-NG never writes to.

Extra streams need one flag, no code change:

```bash
python3 gcs_gamepad.py --stream audio:5601:opus:audio
python3 gcs_gamepad.py --stream rear:5602:h264:video:display
python3 gcs_gamepad.py --stream rear:5602:h265:video:display
```

Repeat `--stream` to add several streams at once; a spec whose name already
exists replaces the default entry. The WFB-NG transmitter has to send each
stream on its own RTP port first: Opus payload 97 for audio, H264 payload 96 or
H265 payload 98 for video.

Audio streams always play through `autoaudiosink`. They open no window, get no
HUD and are not letterboxed, so `:display` does not apply to them. They keep
playing under `--no-video`. The app has no volume control; the GCS routes the
stream to its default audio device.

The audio flag builds exactly:

```
udpsrc port=5601 caps='application/x-rtp, media=audio, encoding-name=OPUS, payload=97'
  ! rtpjitterbuffer latency=50 ! rtpopusdepay ! opusparse
  ! opusdec ! audioconvert ! audioresample ! autoaudiosink
```

A bare `python3 gcs_gamepad.py` still opens one video window. Audio is opt-in.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

No gamepad, GStreamer, or network needed. See `docs/design.md` for the
architecture, the stream model, and the implementation plan.

## Bench smoke test (no WFB-NG)

```bash
# fake FPV feed
gst-launch-1.0 videotestsrc is-live=true ! "video/x-raw,width=1280,height=720" \
  ! x264enc tune=zerolatency ! rtph264pay pt=96 config-interval=1 \
  ! udpsink host=127.0.0.1 port=5600

# fake audio feed
gst-launch-1.0 audiotestsrc is-live=true ! opusenc ! rtpopuspay pt=97 \
  ! udpsink host=127.0.0.1 port=5601

# watch what the app is sending, with the audio stream
python3 gcs_gamepad.py --bench --stream audio:5601:opus:audio
```

The audio run plays the test tone through the GCS audio device. The same
command without `--stream audio:5601:opus:audio` opens one video window and
starts no audio sink.

The 1280x720 test feed should letterbox to 1920x1200 with bars at the top and
bottom. Repeat with a 1920x1080 source, or run `--fullscreen` on the panel, to
confirm the window fills the display without stretching and the HUD stays
readable from arm's length.

## License

See `LICENSE`.
