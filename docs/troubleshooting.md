# WFB-NG link troubleshooting

Practical guide for diagnosing the WFB-NG link between the ground station
(GCS) and the rover. Follow it in order when you do not know what broke, or
jump to a step from the [Quick diagnosis](#quick-diagnosis) tree.

## Repositories and references

| Repo | Path | Role |
|------|------|------|
| basetation | `/home/brian/workspace/basetation` | Ground station: `gcs_gamepad.py`, FPV decode and HUD |
| robocontrol | `/home/brian/workspace/robocontrol` | Rover actuator bridge: MAVLink RC override to PCA9685 |
| wheeli-ng | `/home/brian/workspace/wheeli-ng` | Rover camera and audio systemd services |

In-repo references these steps rely on:

- `basetation/docs/design.md` section 10 (network reference table) and section 6 (robocontrol contract).
- `wheeli-ng/README.md` (camera, audio, example `/etc/wifibroadcast.cfg`).
- `wheeli-ng/configs/wifibroadcast-drone.cfg` and `wheeli-ng/configs/wifibroadcast-gs.cfg`
  (complete reference profiles, branch `fix/wfb-reference-config`; F1).
- `wheeli-ng/research/wfb-ng-udp-audio-streams.md` (wfb-ng 26.11 process model, `streams` replacement rule, peer semantics).
- `robocontrol/README.md` and `robocontrol/config.toml`.

Verification note: claims about the three repos were checked against those
repos. Claims about upstream wfb-ng 26.11 internals (`master.cfg` defaults,
`wfb_keygen`, key file layout, driver names, the `wifibroadcast@` template
unit, the `Unable to decrypt session key` message) were checked against the
upstream `svpcom/wfb-ng` sources and wiki where possible. Statements marked
"(unverified)" could not be confirmed from any available source.

## Symptoms

Current observed state:

- `systemctl` reports `elp-camera`, `wfb-audio-up`, `wfb-audio-down`,
  `wifibroadcast@drone`, and `wifibroadcast@gs` as active.
- `wfb-cli gs` shows no video packets arriving.
- The gamepad HUD on the ground station responds, but the rover does not move
  for any control input.
- Video downlink and control uplink are both dead at the same time. A shared
  cause (WFB-NG stream config, radio layer, or keys) is more likely than two
  independent failures in the camera and robocontrol.

## System overview

```
GROUND STATION (basestation)                     ROVER (drone)
============================                     =============

Control out                                      Actuators
-----------
gamepad                                          robocontrol (Rust)
  -> gcs_gamepad.py (64 Hz)                        UDP listen 0.0.0.0:14550
     RC_CHANNELS_OVERRIDE, MAVLink v2              slew limit + 500 ms watchdog
  -> udpout 127.0.0.1:14550                         -> I2C /dev/i2c-1
  -> wfb-ng [gs_mavlink]                              -> PCA9685 @ 0x40
     local peer must LISTEN 14550                     -> ch0 steer (MAV ch1)
     stream_tx radio port 0x90                       -> ch1 throttle (MAV ch3)
        ~~~ RF 165 @5825 MHz, link_domain "default" ~~~
     => received on rover [drone_mavlink] stream_rx 0x90
        local peer must SEND to 127.0.0.1:14550 (robocontrol)

Video downlink                                   Camera
--------------
gcs_gamepad.py GStreamer                         elp-camera.service
  udpsrc :5600 H264 RTP pt=96                      v4l2src MJPEG 1080p30
  rtph264depay -> decode -> letterbox 1920x1200     -> x264enc
  textoverlay HUD -> videosink                      -> rtph264pay pt=96
  <- wfb-ng [gs_video] stream_rx 0x00               -> udpsink 127.0.0.1:5602
     local peer connects 127.0.0.1:5600          -> wfb-ng [drone_video]
        ~~~ RF 165 @5825 MHz, link_domain "default" ~~~  stream_tx 0x00
                                                        local peer LISTENS 0.0.0.0:5602

Audio (optional)                                  Audio
----------------                                  -----
gcs expects :5601 Opus RTP pt=97                 wfb-audio-up.service (drone mic)
gcs_gamepad --stream audio:5601:opus:audio         alsasrc -> opusenc -> rtpopuspay pt=97
  <- wfb-ng [gs_audio_up] stream_rx 0x40             -> udpsink 127.0.0.1:5700
     local peer connects 127.0.0.1:5601            -> wfb-ng audio_up tx 0x40

Ground mic feeder -> 127.0.0.1:5701              wfb-audio-down.service (drone speaker)
  -> wfb-ng [gs_audio_down] stream_tx 0xC0         wfb-ng audio_down rx 0xC0
                                                     -> 127.0.0.1:5701 -> opusdec -> alsasink
```

Radio ports (decimal in parentheses where useful):

| Direction | Stream | Radio port |
|-----------|--------|------------|
| Rover -> GCS (down) | video | `0x00` |
| Rover -> GCS (down) | mavlink telemetry | `0x10` |
| Rover -> GCS (down) | tunnel | `0x20` |
| Rover -> GCS (down) | audio (drone mic) | `0x40` (64) |
| GCS -> rover (up) | mavlink control | `0x90` (144) |
| GCS -> rover (up) | tunnel | `0xa0` |
| GCS -> rover (up) | audio (ground mic) | `0xc0` (192) |

## How the link works

- `wfb-server`, started by `wifibroadcast@<profile>`, reads
  `/etc/wifibroadcast.cfg` and spawns one `wfb_tx` per transmit stream and one
  `wfb_rx` per receive stream. Configured stream names and radio ports appear
  in the child command lines and in `wfb-cli <profile>`.
- One UDP datagram becomes one WiFi frame, up to 3993 bytes. Raw `udp_direct_*`
  streams are 1:1. MAVLink and tunnel streams aggregate internally and use a
  proxy inside `wfb-server` for their local UDP peer.
- A profile's `streams = [...]` assignment in `/etc/wifibroadcast.cfg`
  replaces the entire list from the built-in `master.cfg`. Adding an audio
  entry by replacing the list without repeating video, mavlink, and tunnel
  removes those streams. The processes stay healthy and systemd still reports
  active, but the old streams no longer exist.
- For one-way streams, the sender side uses `stream_tx` and the receiver side
  uses `stream_rx` with the same radio port. Uplink streams must use the
  128..255 range. Downlink streams use 0..127.
- Local peer semantics for proxy streams (`mavlink`, `udp_proxy`):
  `peer = 'listen://IP:PORT'` makes `wfb-server` bind that port and receive
  local datagrams; `peer = 'connect://IP:PORT'` makes it send decoded radio
  datagrams to that fixed local address. A `listen://` proxy is NAT-like for
  two-way streams: the return path works after the local app sends at least one
  datagram.
- Control path needs both local endpoints correct:
  - Ground: `gcs_gamepad.py` sends to `udpout:127.0.0.1:14550`, so GS
    `wfb-server` must bind 14550 with `[gs_mavlink] peer = 'listen://0.0.0.0:14550'`.
  - Rover: robocontrol binds `0.0.0.0:14550`, so rover `wfb-server` must send
    to it with `[drone_mavlink] peer = 'connect://127.0.0.1:14550'`.
- Radio parameters must match on both ends: `[common] wifi_channel`,
  `link_domain` in `[drone]` / `[gs]`, and the `drone.key` / `gs.key` pair from
  one `wfb_keygen` run.
- There is no reload. Restart the profile unit after any config edit:
  `sudo systemctl restart wifibroadcast@drone` or
  `sudo systemctl restart wifibroadcast@gs`.
- robocontrol sends nothing back and does not answer heartbeats. The GCS cannot
  confirm RF reception from telemetry. Verify the control path with `wfb-cli`
  counters, packet capture, and robocontrol logs.
- robocontrol latches neutral after 500 ms without `RC_CHANNELS_OVERRIDE`. If
  the link drops, outputs hold neutral until fresh RC frames resume.

## Quick diagnosis

```
Both video and control dead, services active
  -> Check wfb-ng stream inventory first ........................ Step 1
  -> Is the streams list missing video/mavlink? ................. Step 2, Defect D1
  -> Are GS/rover mavlink peers on 14550? ....................... Step 2, Defect D2
  -> Do TX counters increment but RX stay zero?
       -> channel / link_domain / keypair / RF range ............. Steps 7, 8, 9

Video dead, control works on the rover
  -> Radio and keys are good. Look at camera, video stream, GCS decode
     ............................................................. Step 6, Defect D1 (video entry only)

Control dead, video works
  -> Radio and keys are good. Look at mavlink streams and local 14550 peers
     ............................................................. Steps 3-5, Defect D2

All services active, wfb-cli shows no stream rows or only audio rows
  -> streams list was replaced .................................. Step 2, Defect D1

GS mavlink TX counter increments, rover mavlink RX counter increments,
robocontrol logs no RC frames
  -> Rover mavlink peer still listening on 14560 instead of sending to 14550
     ............................................................. Step 5, Defect D2

TX counters zero on the sending side
  -> Local sender not feeding wfb-ng, or local peer wrong ...... Steps 3-4

TX counters increment on one end, RX counters stay zero on the other
  -> Radio mismatch, key mismatch, range or jamming ............. Steps 7-9

Audio missing but video and control work
  -> Local port and RTP payload convention mismatch ............. Step 10, Defect D3

MAVLink reaches robocontrol but rover does not move
  -> Watchdog latch, PCA9685, I2C, ESC/servo power .............. Step 11
```

## Troubleshooting steps

Run commands on the host named in each step: **GS** for the ground station,
**drone** for the rover.

### Step 1. Verify the running wfb-ng units and spawned streams

**What to check.** All expected child processes exist for the active profile:
video, mavlink, tunnel, and both audio streams. A missing child means the
profile's `streams` list does not contain that stream.

**Commands (drone):**

```bash
systemctl status wifibroadcast@drone --no-pager
journalctl -xu wifibroadcast@drone -n 200 --no-pager | grep -E 'wfb_tx|wfb_rx|wfb-server'
wfb-cli drone
```

**Commands (GS):**

```bash
systemctl status wifibroadcast@gs --no-pager
journalctl -xu wifibroadcast@gs -n 200 --no-pager | grep -E 'wfb_tx|wfb_rx|wfb-server'
wfb-cli gs
```

**Expected if healthy.** Journal shows these radio ports in the child
arguments:

- Drone: `wfb_tx` for `-p 0` (video), `-p 16` (mavlink TX, 0x10), `-p 64`
  (audio_up, 0x40); `wfb_rx` for `-p 144` (mavlink RX, 0x90), `-p 192`
  (audio_down, 0xc0). Tunnel may add its own children.
- GS: `wfb_rx` for `-p 0` (video), `-p 16` (mavlink RX, 0x10), `-p 64`
  (audio_up, 0x40); `wfb_tx` for `-p 144` (mavlink TX, 0x90), `-p 192`
  (audio_down, 0xc0).
- `wfb-cli gs` and `wfb-cli drone` list each configured stream with non-error
  counters. Idle RX streams may show 0 until the peer sends; listed stream
  names must match the expected set.

**Finding.** If video or mavlink rows are absent, the `streams` list was
replaced or truncated. Go to [Step 2](#step-2-inspect-the-effective-config-and-compare-with-the-reference)
and [Defect D1](#d1-streams-list-replacement-drops-videomavlink). If
the audio rows are absent, go to [Step 10](#step-10-check-audio-port-and-rtp-payload-convention)
if audio matters, but continue the video/control diagnosis first.

### Step 2. Inspect the effective config and compare with the reference

This comparison is automated by `wheeli-ng/scripts/verify-deployment.sh
--profile drone|gs`: its stream-inventory check catches a replaced `streams`
list (D1) and its drift check compares `/etc/wifibroadcast.cfg` semantically
against the reference config (`--report-diff` for the byte diff). The manual
commands below show the same inspection.

**What to check.** The contents of `/etc/wifibroadcast.cfg` on both hosts:
the full `streams` list, every `peer` section, `wifi_channel`, `link_domain`,
`stats_port`, and `api_port`. The config is INI; later files override keys.

**Commands (both hosts):**

```bash
sudo cp /etc/wifibroadcast.cfg /tmp/wifibroadcast.cfg.bak
sudo cat /etc/wifibroadcast.cfg
grep -nE 'streams|peer|wifi_channel|link_domain|stats_port|api_port|service_type|stream_tx|stream_rx' /etc/wifibroadcast.cfg
```

Locate the built-in defaults if you need to compare inherited profiles:

```bash
python3 -c "import os, wfb_ng; print(os.path.dirname(wfb_ng.__file__))"
# master.cfg sits in conf/master.cfg under that directory
```

Save the complete reference profile for this host from the
[corrected reference](#corrected-etcwifibroadcastcfg-reference) to
`/tmp/ref-gs.cfg` (or `/tmp/ref-drone.cfg`), or copy it from
`wheeli-ng/configs/wifibroadcast-<profile>.cfg`, then compare only the keys
that matter. Default keys inherited from `master.cfg` need not appear in your
file.

```bash
# Show effective non-default settings
diff -u <(grep -vE '^\s*(#|$)' /tmp/ref-gs.cfg) <(grep -vE '^\s*(#|$)' /etc/wifibroadcast.cfg)
```

**Expected if healthy.**

- Drone `streams` contains `video` with `stream_tx: 0x00`, `mavlink` with
  `stream_rx: 0x90` and `stream_tx: 0x10`, `tunnel` if used, and the audio
  entries if enabled.
- GS `streams` contains `video` with `stream_rx: 0x00`, `mavlink` with
  `stream_rx: 0x10` and `stream_tx: 0x90`, `tunnel` if used, and audio entries
  if enabled.
- Peer sections exist and match the local owners:

| Host | Profile section | Correct peer | Why |
|------|-----------------|--------------|-----|
| GS | `[gs_video]` | `connect://127.0.0.1:5600` | sends video to `gcs_gamepad.py` |
| GS | `[gs_mavlink]` | `listen://0.0.0.0:14550` | receives control from `gcs_gamepad.py` |
| Drone | `[drone_video]` | `listen://0.0.0.0:5602` | receives video from `elp-camera.service` |
| Drone | `[drone_mavlink]` | `connect://127.0.0.1:14550` | sends control to `robocontrol` |
| Drone | `[drone_audio_up]` | `listen://127.0.0.1:5700` | receives mic RTP from `wfb-audio-up.service` |
| Drone | `[drone_audio_down]` | `connect://127.0.0.1:5701` | sends speaker RTP to `wfb-audio-down.service` |
| GS | `[gs_audio_up]` | `connect://127.0.0.1:5601` | sends received RTP to GCS audio decoder |
| GS | `[gs_audio_down]` | `listen://127.0.0.1:5701` | receives ground mic RTP |

**Finding.** Missing `video` or `mavlink` entries means D1. Wrong
`[gs_mavlink]` / `[drone_mavlink]` peer means D2. Audio port or payload
conflict means D3. If `wifi_channel` or `link_domain` differs between hosts,
go to [Step 7](#step-7-verify-radio-channel-and-link-domain).

### Step 3. Check local UDP sockets and ports

**What to check.** The processes that should own each UDP port are listening,
and no other process is bound to the same port. Use `ss -ulnp` for listeners,
and `tcpdump` for traffic.

**Commands (both hosts):**

```bash
sudo ss -ulnp | grep -E ':(14550|14560|5600|5601|5602|5700|5701)\b'
```

**Expected if healthy.**

| Host | Port | Expected owner |
|------|------|----------------|
| GS | 14550 | `wfb-server` (`python3`) listening for `gcs_gamepad.py` MAVLink |
| GS | 5600 | `gcs_gamepad.py` (or GStreamer thread) as `udpsrc` for FPV video |
| GS | 5601 | GStreamer audio `udpsrc` when `--stream audio:5601:opus:audio` is used |
| GS | 5701 | `wfb-server` (`[gs_audio_down]` listen peer, ground mic uplink) |
| Drone | 14550 | `robocontrol` bound to `0.0.0.0:14550` |
| Drone | 14560 | no listener when `[drone_mavlink]` uses `connect://127.0.0.1:14550` |
| Drone | 5602 | `wfb-server` listening for `elp-camera.service` video |
| Drone | 5700 | `wfb-server` audio_up listener (and `wfb-audio-up` sends here) |
| Drone | 5701 | `wfb-audio-down.service` GStreamer `udpsrc` |

**Finding.** On GS, if nothing listens on 14550, `[gs_mavlink]` is still
`connect://127.0.0.1:14550` (upstream default) instead of `listen://`. That
alone breaks control even when everything else is healthy. Go to D2. If a
stale process owns 5600 or 14550, stop it and restart the owner. On drone, if
`wfb-server` listens on 14560, D2 is present.

Capture local traffic around the handoff points:

```bash
# GS: control leaving gcs_gamepad.py toward wfb-ng
sudo tcpdump -c 10 -ni lo -vv udp port 14550
# GS: control arriving at wfb-ng, optional payload peek
sudo ngrep -d lo -t -q '' udp port 14550
# GS: video arriving from wfb-ng at GCS decoder
sudo tcpdump -c 10 -ni lo -vv udp port 5600

# Drone: MAVLink from wfb-ng to robocontrol
sudo tcpdump -c 10 -ni lo -vv udp port 14550
sudo tcpdump -c 10 -ni lo -vv udp port 14560
# Drone: camera RTP going to wfb-ng
sudo tcpdump -c 10 -ni lo -vv udp port 5602
# Drone: audio RTP
sudo tcpdump -c 10 -ni lo -vv udp port 5700
sudo tcpdump -c 10 -ni lo -vv udp port 5701
```

Install `ngrep` only if you need payload peeks; `tcpdump` is sufficient for
rates and endpoints. On GS, `udp port 14550` should show roughly 64 datagrams
per second from `gcs_gamepad.py` even while disarmed (neutral frames). On
drone, `udp port 14550` should show incoming datagrams from wfb-ng at the same
rate when control works. On drone, `udp port 5602` should show video RTP
packets whenever `elp-camera.service` is active.

**Finding.**

- No packets on GS loopback 14550 while `gcs_gamepad.py` runs: sender thread
  failed or it sends to another host/port. Check the GCS HUD link state and
  `--host` / `--port`; see Step 4.
- Packets on GS 14550 but no listener shown by `ss`: D2, GS side.
- Packets on drone 14560 instead of 14550: D2, rover side.
- No packets on drone 5602: camera source problem, go to Step 6.
- Packets on drone 5602 and none on GS 5600: WFB-NG video stream or radio
  problem, continue to Steps 6 and 9.

### Step 4. Confirm the GCS sends control into wfb-ng

**What to check.** `gcs_gamepad.py` is running, the sender thread is alive, and
MAVLink datagrams reach the GS wfb-ng local peer. Then check the GS radio TX
counter for the mavlink stream.

**Commands (GS):**

```bash
pgrep -af gcs_gamepad.py
sudo tcpdump -c 5 -ni lo -vv udp port 14550
wfb-cli gs
```

If the app is not running under systemd, start it in the foreground with the
HUD visible:

```bash
python3 /home/brian/workspace/basetation/gcs_gamepad.py --no-video
```

For a bench check that bypasses the arm gate and input watchdog:

```bash
python3 /home/brian/workspace/basetation/gcs_gamepad.py --bench --no-video
```

**Expected if healthy.**

- `tcpdump` prints 5 packets quickly (about 64 per second for RC overrides,
  plus a 1 Hz heartbeat).
- `wfb-cli gs` shows the `mavlink` stream with a nonzero TX rate (roughly 65
  frames/s plus overhead) when the gamepad is connected. The HUD reports link
  state up, not down.
- `journalctl` for the `gcs_gamepad` unit (example:
  `scripts/systemd/gcs-gamepad.service`; it runs from a shell until you
  install that user unit — see D4) shows no connection retry errors, and the
  script's own stderr stays free of `MAVLink connect ... failed ... retrying`
  messages.

**Finding.**

- No packets from gcs_gamepad: verify gamepad detection (`--calibrate`),
  check the script stderr for `MAVLinkSender` retry or socket errors, and
  confirm the destination is `udpout:127.0.0.1:14550` (default).
- Packets on 14550 but GS `mavlink` TX counter stays zero: `[gs_mavlink]` is
  not listening on 14550 or the mavlink stream is missing from `streams`.
  Fix D1 or D2.
- GS `mavlink` TX counter increments, rover `mavlink` RX does not: go to
  Step 7 (radio channel), Step 8 (keys), Step 9 (RF conditions).
- GS `mavlink` TX increments and rover `mavlink` RX increments, but
  robocontrol logs no frames: go to Step 5; usually the rover peer still sends
  to 14560 or robocontrol is not running.

### Step 5. Confirm control delivery to robocontrol and the PCA9685

**What to check.** Rover wfb-ng receives mavlink on radio port `0x90`, forwards
it to `127.0.0.1:14550`, robocontrol logs the first RC override and drives the
outputs. Also check the watchdog state and I2C hardware.

**Commands (drone):**

```bash
systemctl status robocontrol.service --no-pager 2>/dev/null || pgrep -af robocontrol
sudo ss -ulnp | grep ':14550\b'
sudo tcpdump -c 10 -ni lo -vv udp port 14550
wfb-cli drone
```

If robocontrol runs in a shell, start it with debug logs from its working
directory:

```bash
cd /home/brian/workspace/robocontrol
RUST_LOG=debug ./target/release/robocontrol
```

Journals from wfb-ng and robocontrol:

```bash
journalctl -xu wifibroadcast@drone -n 100 --no-pager
journalctl -u robocontrol.service -n 100 --no-pager 2>/dev/null
```

**Expected if healthy.**

- `ss` shows `robocontrol` listening on `0.0.0.0:14550`.
- `tcpdump` on 14550 shows inbound MAVLink datagrams from wfb-ng (loopback,
  source port ephemeral, destination 14550) at about 64/s.
- `wfb-cli drone` shows the `mavlink` stream RX counter incrementing for radio
  port `0x90`.
- robocontrol logs the startup lines from `robocontrol/README.md`:

  ```text
  Config loaded: 2 active channels, I2C path=/dev/i2c-1, port=14550, 50 Hz
  MAVLink listener on 0.0.0.0:14550
  PCA9685 on /dev/i2c-1 at 50 Hz (prescale 121, 19988 us period)
  RC_CHANNELS_OVERRIDE received — driving outputs
  ```

- At `RUST_LOG=debug`, each received frame is logged and no
  `no RC overrides for 500ms` latch appears while the GCS sends.

**Finding.**

- No packets on 14550 on drone: either wfb-ng radio RX is not getting them
  (Steps 7-9) or `[drone_mavlink]` sends elsewhere. If `ss` shows wfb-ng on
  14560, the config still has the upstream default. Fix D2.
- robocontrol logs `No RC overrides received in 2s — check basestation/WFB link`
  and no frames arrive: same as above.
- Frames arrive, robocontrol logs the watchdog latch message
  `no RC overrides for 500ms — outputs to neutral`, but the GCS is sending:
  check for intermittent link gaps, UDP buffer drops, and Wi-Fi loss; the link
  must deliver gaps well under 500 ms.
- Frames arrive continuously but no movement: check `i2cdetect -y 1` shows
  `0x40`, confirm `[i2c]` and `[[channel]]` in `config.toml`, confirm external
  BEC power to the PCA9685 servo rail, and test the servo/ESC directly. The
  PCA9685 address and channel mapping are documented in `robocontrol/README.md`.

### Step 6. Check the video source, video stream, and GCS decode

**What to check.** Isolate the camera/encoder and the GCS decoder from the
radio. A video-only failure points here; if control is also dead, fix the
shared link cause first.

**Commands (drone):**

```bash
systemctl status elp-camera.service --no-pager
journalctl -u elp-camera.service -n 100 --no-pager
v4l2-ctl --list-devices
v4l2-ctl -d /dev/video0 --list-formats-ext | head -40
sudo tcpdump -c 10 -ni lo -vv udp port 5602
wfb-cli drone
```

Decode the local RTP stream on the drone to prove the pipeline:

```bash
gst-launch-1.0 -v udpsrc port=5602 \
  caps="application/x-rtp,media=video,clock-rate=90000,encoding-name=H264,payload=96" \
  ! rtph264depay ! h264parse ! decodebin ! fakesink sync=false
```

If that fails, test capture without the network using the command in
`wheeli-ng/README.md` (section "Verify") or run the active `ExecStart` from
`/etc/systemd/system/elp-camera.service` in a shell.

**Commands (GS):**

```bash
sudo tcpdump -c 10 -ni lo -vv udp port 5600
wfb-cli gs
```

Test the GCS decoder with a local fake feed (no WFB-NG):

```bash
gst-launch-1.0 videotestsrc is-live=true ! "video/x-raw,width=1280,height=720" \
  ! x264enc tune=zerolatency ! rtph264pay pt=96 config-interval=1 \
  ! udpsink host=127.0.0.1 port=5600
python3 gcs_gamepad.py
```

**Expected if healthy.**

- `elp-camera.service` active with no restart loop; journal has no GStreamer
  negotiation or `Device or resource busy` errors.
- `tcpdump` on 5602 shows H264 RTP packets; decoding with `fakesink` exits
  cleanly and processes frames.
- `wfb-cli drone` shows `video` TX packets; `wfb-cli gs` shows `video` RX
  packets.
- `tcpdump` on GS 5600 shows inbound RTP; `gcs_gamepad.py` shows the letterboxed
  video window and moving HUD.

**Finding.**

- No packets on 5602: camera service, `/dev/video0` node, USB bandwidth, or
  encoder error. Go to D1 if the video stream is missing from wfb-ng, otherwise
  fix the camera unit per `wheeli-ng/README.md`.
- Packets on 5602 but `wfb-cli drone` has no `video` TX or `wfb-cli gs` has no
  `video` RX: D1 (stream entry removed) or Steps 7-9 (radio/keys).
- Packets on GS 5600 but no window: GStreamer decode or pipeline issue, not
  WFB-NG. Check terminal stderr and required GStreamer packages in
  `basetation/docs/design.md` section 10.

### Step 7. Verify radio channel and link domain

**What to check.** Both ends use the same WiFi channel and the same
`link_domain`, and the wfb-ng service actually set the channel on the adapter.

**Commands (both hosts):**

```bash
grep -nE 'wifi_channel|link_domain' /etc/wifibroadcast.cfg
cat /etc/default/wifibroadcast
iw dev
iw dev <wlan-interface> info
ethtool -i <wlan-interface>
```

Replace `<wlan-interface>` with the actual monitor interface from `iw dev`.
If `WFB_NICS` is not set, wfb-ng is expected to auto-detect the compatible
adapter (unverified upstream behavior; confirm with `iw dev` and the
`wifibroadcast@` journal that the interface ended up in monitor mode).

**Expected if healthy.**

- `wifi_channel` is the same on both hosts (upstream default `165` at 5825 MHz)
  unless intentionally using per-card overrides that still match in frequency.
- `link_domain` is identical on both hosts (default `"default"`). The hash of
  this string becomes part of the link ID; a mismatch drops every frame.
- `iw dev <if>` shows `type monitor` and the matching channel/frequency
  (channel 165, 5825 MHz) after `wifibroadcast` starts.
- `ethtool -i` reports the patched driver (`rtl88xxau_wfb` or `rtl8812eu`) or
  the supported AR9350 path.

**Finding.** Different channel, frequency, or `link_domain` explains all
streams failing at once. Set both ends to the same values, restart both
`wifibroadcast@` units, and retest Steps 1 and 5. Wrong driver or monitor mode
failure appears in `journalctl -xu wifibroadcast@drone` / `@gs`.

### Step 8. Verify the keypair correspondence

**What to check.** The drone has `/etc/drone.key` and the GS has `/etc/gs.key`
from the same `wfb_keygen` run. Both files are 64 bytes and mode 0600. The
journal has no encryption or authentication errors.

**Commands (both hosts):**

```bash
stat -c '%n size=%s mode=%a' /etc/drone.key /etc/gs.key 2>/dev/null
sudo sha256sum /etc/drone.key /etc/gs.key 2>/dev/null
journalctl -xu wifibroadcast@drone -n 200 --no-pager | grep -iE 'decrypt|encrypt|key|auth'
journalctl -xu wifibroadcast@gs -n 200 --no-pager | grep -iE 'decrypt|encrypt|key|auth'
```

**Expected if healthy.**

- On drone: `/etc/drone.key` exists, size 64 bytes, mode 600.
- On GS: `/etc/gs.key` exists, size 64 bytes, mode 600.
- Each installed file's SHA-256 matches the corresponding file from the
  `wfb_keygen` run that produced the pair. Record hashes at generation time:

  ```bash
  mkdir -p /tmp/wfb-keygen-check && cd /tmp/wfb-keygen-check
  wfb_keygen
  sha256sum drone.key gs.key
  ```

  The two files are different by design: `drone.key` contains the drone secret
  plus the GS public key; `gs.key` contains the GS secret plus the drone public
  key. Do not expect the two hashes to be equal. The drone's hash must match the
  `drone.key` from the matching generation run, and the GS hash must match its
  `gs.key`.

- If original hashes were not recorded and encryption errors appear, generate
  a new pair and install both halves together:

  ```bash
  wfb_keygen
  sudo install -m 600 drone.key /etc/drone.key   # on the drone
  sudo install -m 600 gs.key /etc/gs.key         # on the GS
  sudo systemctl restart wifibroadcast@drone     # on the drone
  sudo systemctl restart wifibroadcast@gs        # on the GS
  ```

  The installed binary on wfb-ng is named `wfb_keygen` (underscore).

**Finding.** Mismatched keys drop every encrypted stream while all services
remain active. Replace both keys together and restart both ends. A key mismatch
makes the receiver log `Unable to decrypt session key` in the wfb-ng journal
(upstream wfb-ng `src/rx.cpp`; verified against the upstream wiki Encryption
page, not from these repos).

### Step 9. Radio range, interference, and jamming sanity test

**What to check.** RF conditions when stream configuration and keys look
correct. Check packet counters, per-stream loss/RSSI in `wfb-cli`, and run a
short-range test.

**Commands (GS):**

```bash
wfb-cli gs
# repeat while watching link rate, per-stream tx/rx, loss, MCS, RSSI
watch -n 1 wfb-cli gs
```

**Commands (drone):**

```bash
wfb-cli drone
# check adapter TX power / region logs
journalctl -xu wifibroadcast@drone -n 200 --no-pager | grep -iE 'channel|power|tx|rssi|error'
```

**Expected if healthy.**

- Both `wfb-cli` views show the link up and active streams, with RX packet
  rates matching TX and low/zero loss.
- Bring the two radios within a few metres with antennas attached; the link
  should come up immediately and stream counters should rise.

**Finding.**

- RX stays zero with the radios next to each other: channel, key, driver, or
  config problem (Steps 1, 2, 7, 8), not distance.
- Works close and fails at range: antenna orientation, TX power, region
  setting, MCS/bandwidth, obstacle or interference issue. Check
  `/etc/modprobe.d/wfb.conf` and the radio profile (`base`) settings. Add a
  directional antenna or reduce bandwidth/MCS increase reliability.
- Link counters show heavy RX loss or drops: reduce video bitrate with
  `elp-camera.service` (`bitrate=`), raise FEC for video (`fec_k`/`fec_n`),
  change channel, or improve antennas. For control, ensure enough margin that
  the 500 ms watchdog does not trip.

### Step 10. Check audio port and RTP payload convention

**What to check.** Audio is optional and does not cause the video/control
failure, but port and RTP payload mismatches break it. The original repositories
disagreed on both (defect D3); wheeli-ng branch `fix/wfb-reference-config`
(F2) aligned them on port `5601` and RTP payload `97`.

**Commands (drone and GS):**

```bash
sudo ss -ulnp | grep -E ':(5601|5700|5701)\b'
sudo tcpdump -c 10 -ni lo -vv udp port 5601
sudo tcpdump -c 10 -ni lo -vv udp port 5700
sudo tcpdump -c 10 -ni lo -vv udp port 5701
systemctl status wfb-audio-up.service wfb-audio-down.service --no-pager
journalctl -u wfb-audio-up.service -u wfb-audio-down.service -n 100 --no-pager
wfb-cli drone
wfb-cli gs
```

Decode the drone mic stream on the GS (port 5601, payload 97):

```bash
gst-launch-1.0 -v udpsrc port=5601 \
  caps="application/x-rtp,media=audio,payload=97,clock-rate=48000,encoding-name=OPUS" \
  ! rtpjitterbuffer latency=50 ! rtpopusdepay ! opusdec \
  ! audioconvert ! audioresample ! autoaudiosink
```

**Expected if healthy.**

- Drone `wfb-audio-up.service` sends Opus RTP payload 97 to
  `127.0.0.1:5700`; GS wfb-ng `[gs_audio_up]` forwards it to
  `127.0.0.1:5601`.
- Basestation plays audio with
  `python3 gcs_gamepad.py --stream audio:5601:opus:audio` and its caps expect
  `payload=97` on port 5601.
- `wfb-cli drone` shows `audio_up` TX and `audio_down` RX counters;
  `wfb-cli gs` shows `audio_up` RX and `audio_down` TX counters.

**Finding.** If the drone sends to 5700 and `wfb-cli` shows audio TX but the GS
has no listener on 5601, run `gcs_gamepad.py --stream audio:5601:opus:audio`
or check that the GCS audio decoder is active. If installed wheeli-ng units
still use payload 96 or the old GS receive port, reinstall them from branch
`fix/wfb-reference-config` (F2). See D3.

### Step 11. Check motor/actuator hardware only after MAVLink is confirmed

**What to check.** When robocontrol logs received `RC_CHANNELS_OVERRIDE` frames
but the rover still does not move, isolate the last 30 cm: I2C bus, PCA9685,
power, servo/ESC, and config channels.

**Commands (drone):**

```bash
i2cdetect -y 1
# expect 0x40 when jumpers are open
journalctl -u robocontrol.service -n 100 --no-pager 2>/dev/null
RUST_LOG=debug ./target/release/robocontrol   # from the config.toml directory
```

Check these in `robocontrol/config.toml`:

- `[i2c] address = 0x40`, `path = "/dev/i2c-1"`.
- `[mav] port = 14550`.
- `[[channel]]` maps `pwm_channel = 0` to `mavlink_channel = 1` (steering) and
  `pwm_channel = 1` to `mavlink_channel = 3` (throttle).
- External BEC supplies the PCA9685 `V+` servo rail (5-6 V), not the Pi 3.3 V
  rail.

**Expected if healthy.** `i2cdetect` shows `0x40`; robocontrol logs frames and
`driving outputs`; logs no `no RC overrides for 500ms` latch while control is
sending; servo and ESC respond with wheels off the ground.

**Finding.** Frames arriving but no PWM: I2C/PCA9685/power/wiring issue. No
frames arriving: return to Steps 1-5.

## Known configuration defects in this system

These defects explain why every service can be active while both video and
control are dead. Fix them in order; D1 and D2 are the most likely causes of
the current outage.

### D1. `streams` list replacement drops video/mavlink

The `streams` key of a top-level profile replaces the whole list inherited
from `master.cfg` (an INI key, not a merge). An operator who hand-writes only
the audio entries into `/etc/wifibroadcast.cfg` replaces the inherited
`streams` list with one containing no video, mavlink, or tunnel entry. Result:
audio may run, `systemd` reports active, `wfb-cli` shows no video, and control
is dead.

The `wheeli-ng` reference configs (`configs/wifibroadcast-drone.cfg` and
`configs/wifibroadcast-gs.cfg`, F1) are not truncated: each repeats the video,
mavlink, tunnel, and audio entries and carries every local peer section
(`[drone_video]`, `[drone_mavlink]`, `[drone_tunnel]`, `[drone_audio_up]`,
`[drone_audio_down]`, `[gs_video]`, `[gs_mavlink]`, `[gs_tunnel]`,
`[gs_audio_up]`, `[gs_audio_down]`). Install them as complete files. If you
redefine a section, inheritance is per key, so carry the full corrected
settings (D2).

The `streams` list must always repeat every stream the host needs, and every
stream's local peer must be correct (D2).

### D2. MAVLink peer mismatch (14550 vs 14560, GS listen vs connect)

Upstream `master.cfg` targets QGroundControl-style endpoints, not this rig:

- `[gs_mavlink] peer = 'connect://127.0.0.1:14550'` makes wfb-server send
  decoded radio packets to 14550 and listen on an ephemeral local port. It
  never binds 14550 to receive `gcs_gamepad.py`'s `udpout:127.0.0.1:14550`
  datagrams. Upstream ships a commented `# peer = 'listen://0.0.0.0:14550'`
  line; this rig needs the listen form.
- `[drone_mavlink] peer = 'listen://0.0.0.0:14560'` makes wfb-server bind
  14560 on the drone. `robocontrol` binds `0.0.0.0:14550`. No process bridges
  14560 to 14550, so received control frames go nowhere. The drone needs
  `connect://127.0.0.1:14550` to send decoded frames to robocontrol.

This defect breaks control on an otherwise healthy radio link, and it is easy
to miss because both services are active and audio/video can still fail for
D1 at the same time.

### D3. Audio port and RTP payload conflict

Before F2, `wheeli-ng` units and README used drone-local ports 5700 (mic
uplink) and 5701 (speaker downlink) and sent `rtpopuspay pt=96`, while the
ground receive example used `udpsrc port=5700`. `basetation` (`gcs_gamepad.py`
`CODECS["opus"]`, `docs/design.md` sections 5 and 10) expects Opus on UDP
port 5601 with RTP payload type 97: `--stream audio:5601:opus:audio`.

The mismatch is fixed in wheeli-ng on branch `fix/wfb-reference-config` (F2):
both audio units use payload 97 and `configs/wifibroadcast-gs.cfg` delivers
drone-mic audio to `127.0.0.1:5601` (`[gs_audio_up]`). If audio fails, verify
the installed units and config match that branch. Audio failure does not
affect video or control.

### D4. Deployment assumptions that hide these defects

- `robocontrol` shipped no systemd unit; an example now exists at
  `robocontrol/scripts/systemd/robocontrol.service` (branch
  `fix/robocontrol-deploy-unit`). An operator starting it by hand from a
  shell may still not have it running after reboot or from the right working
  directory; `config.toml` is resolved relative to the process working
  directory.
- `gcs_gamepad.py` ran manually with no systemd unit; an example user-level
  unit now ships at `scripts/systemd/gcs-gamepad.service` in this repo. Its
  HUD can look alive while the sender fails to open or send to the GS peer.
- `wheeli-ng` ships units for camera and audio only. The deployment script
  `wheeli-ng/scripts/verify-deployment.sh --profile drone|gs` (F5) checks that
  the installed `/etc/wifibroadcast.cfg` contains all required streams, that
  the required listeners exist, that `wifi_channel` / `link_domain` match, and
  that the installed keypair matches, but it is a manual pre-flight step, not
  a startup gate.
- All components report "running" independently because wfb-server does not
  fail when a stream is dropped from the list or when a peer points at an
  unused port.

## Corrected `/etc/wifibroadcast.cfg` reference

Adopt these complete files on both hosts. The audio entries reflect the F2
convention implemented in the wheeli-ng branch; if you are not running the
audio units yet, keep the video/mavlink/tunnel entries and omit the audio
entries (audio failure does not affect video or control).

### Drone `/etc/wifibroadcast.cfg`

```ini
[common]
wifi_channel = 165
wifi_region = 'BO'

# Audio radio parameters: low latency, single-loss recovery.
[audio_base]
frame_type = 'data'
fec_k = 1
fec_n = 2
fec_timeout = 20
fec_delay = 0

# Local peers on the drone.
[drone_video]
peer = 'listen://0.0.0.0:5602'          # elp-camera.service sends here

[drone_mavlink]
peer = 'connect://127.0.0.1:14550'      # deliver received control to robocontrol

[drone_tunnel]
ifname = 'drone-wfb'
ifaddr = '10.5.0.2/24'
default_route = False

[drone_audio_up]
peer = 'listen://127.0.0.1:5700'        # wfb-audio-up.service sends mic RTP here

[drone_audio_down]
peer = 'connect://127.0.0.1:5701'       # wfb-audio-down.service listens here

[drone]
streams = [
    {'name': 'video',      'stream_rx': None, 'stream_tx': 0x00, 'service_type': 'udp_direct_tx', 'profiles': ['base', 'drone_base', 'video', 'drone_video']},
    {'name': 'mavlink',    'stream_rx': 0x90, 'stream_tx': 0x10, 'service_type': 'mavlink',        'profiles': ['base', 'drone_base', 'mavlink', 'drone_mavlink']},
    {'name': 'tunnel',     'stream_rx': 0xa0, 'stream_tx': 0x20, 'service_type': 'tunnel',         'profiles': ['base', 'drone_base', 'tunnel', 'drone_tunnel']},
    {'name': 'audio_up',   'stream_rx': None, 'stream_tx': 0x40, 'service_type': 'udp_proxy',      'profiles': ['base', 'drone_base', 'audio_base', 'drone_audio_up']},
    {'name': 'audio_down', 'stream_rx': 0xc0, 'stream_tx': None, 'service_type': 'udp_direct_rx',  'profiles': ['base', 'drone_base', 'audio_base', 'drone_audio_down']}
    ]
stats_port = 8002
api_port = 8102
link_domain = "default"
```

### Ground station `/etc/wifibroadcast.cfg`

```ini
[common]
wifi_channel = 165
wifi_region = 'BO'

[audio_base]
frame_type = 'data'
fec_k = 1
fec_n = 2
fec_timeout = 20
fec_delay = 0

# Local peers on the ground station.
[gs_video]
peer = 'connect://127.0.0.1:5600'       # gcs_gamepad.py receives FPV video here

[gs_mavlink]
peer = 'listen://0.0.0.0:14550'         # must listen for gcs_gamepad.py udpout

[gs_tunnel]
ifname = 'gs-wfb'
ifaddr = '10.5.0.1/24'
default_route = False

[gs_audio_up]
peer = 'connect://127.0.0.1:5601'       # F2 target for GCS audio decoder

[gs_audio_down]
peer = 'listen://127.0.0.1:5701'        # ground microphone sender feeds this

[gs]
streams = [
    {'name': 'video',      'stream_rx': 0x00, 'stream_tx': None, 'service_type': 'udp_direct_rx', 'profiles': ['base', 'gs_base', 'video', 'gs_video']},
    {'name': 'mavlink',    'stream_rx': 0x10, 'stream_tx': 0x90, 'service_type': 'mavlink',        'profiles': ['base', 'gs_base', 'mavlink', 'gs_mavlink']},
    {'name': 'tunnel',     'stream_rx': 0x20, 'stream_tx': 0xa0, 'service_type': 'tunnel',         'profiles': ['base', 'gs_base', 'tunnel', 'gs_tunnel']},
    {'name': 'audio_up',   'stream_rx': 0x40, 'stream_tx': None, 'service_type': 'udp_direct_rx',  'profiles': ['base', 'gs_base', 'audio_base', 'gs_audio_up']},
    {'name': 'audio_down', 'stream_rx': None, 'stream_tx': 0xc0, 'service_type': 'udp_proxy',      'profiles': ['base', 'gs_base', 'audio_base', 'gs_audio_down']}
    ]
stats_port = 8003
api_port = 8103
link_domain = "default"
```

Notes:

- Video downlink uses radio port `0x00`. If a reverse video stream is ever
  added, allocate an uplink radio port in the 128..255 range, for example
  `0x80` (`stream_tx: 0x80` on GS, `stream_rx: 0x80` on drone), with its own
  peer sections. The current system has no uplink video stream.
- `link_domain` must be identical on both ends. `wifi_channel` under
  `[common]` must be identical unless per-card maps resolve to the same
  frequency.
- Restart both profiles after editing. There is no reload:

  ```bash
  sudo systemctl restart wifibroadcast@drone   # on drone
  sudo systemctl restart wifibroadcast@gs      # on GS
  ```

- Minimum restore for the current outage if you are not fixing audio yet:
  keep the full drone and gs `streams` lists (video, mavlink, tunnel), add
  `[gs_mavlink] peer = 'listen://0.0.0.0:14550'`, and set
  `[drone_mavlink] peer = 'connect://127.0.0.1:14550'`.

## Fixes

Each troubleshooting step maps to a concrete fix below.

| Step | Finding | Fix |
|------|---------|-----|
| 1 | Missing stream child/row | Fix 1 (restore full `streams` list) |
| 2 | Truncated streams / wrong peers | Fix 1 and Fix 2 |
| 3 | No listener on GS 14550, listener on drone 14560 | Fix 2 |
| 4 | GCS packets not reaching wfb-ng | Fix 2 (GS listen peer); verify `gcs_gamepad.py` destination |
| 5 | Frames received but no outputs | Fix 6 (robocontrol/PCA9685/I2C) |
| 6 | Video missing from local source | Fix 4 (camera unit/video stream entry) or Fix 1 |
| 7 | Channel / link_domain mismatch | Fix 3 (align radio config, restart both) |
| 8 | Keypair mismatch | Fix 3 (install matching keypair, restart both) |
| 9 | TX increments, RX zero at short range | Fix 3 (radio/key/channel); Fix 5 (RF/range/power tuning) |
| 10 | Audio port/payload mismatch | Fix 4 (align audio to 5601/pt=97, F2) |
| 11 | MAVLink arrives, no movement | Fix 6 (watchdog, PCA9685, power, wiring) |

### Fix 1. Restore the complete `streams` list and peer sections

Apply the [Drone](#drone-etcwifibroadcastcfg) and
[GS](#ground-station-etcwifibroadcastcfg) reference configs. Keep every stream
the host uses (video, mavlink, tunnel, audio) in the list even when adding one
new stream. Restart both profiles.

### Fix 2. Correct the MAVLink local peers

- GS: `[gs_mavlink] peer = 'listen://0.0.0.0:14550'`
- Drone: `[drone_mavlink] peer = 'connect://127.0.0.1:14550'`

Restart `wifibroadcast@gs` and `wifibroadcast@drone`. Verify with `ss -ulnp`
(Step 3) and `wfb-cli` counters (Steps 4-5).

### Fix 3. Align radio layer and keys

Make `wifi_channel`, `link_domain`, and the keypair match on both ends. Record
keypair SHA-256 hashes at generation; install `drone.key` on the drone and
`gs.key` on the GS. Restart both profiles.

### Fix 4. Repair video-only or audio-only paths

- Video source: verify `elp-camera.service`, `/dev/video0`, and the decode
  smoke test in Step 6.
- Audio: the F2 alignment is in wheeli-ng (`fix/wfb-reference-config`);
  ensure the installed units send/expect RTP payload 97 and the GS config
  delivers to 5601. Use `python3 gcs_gamepad.py --stream audio:5601:opus:audio`.

### Fix 5. Improve RF margin

If counters work at short range and fail at distance, adjust antennas, TX
power, channel, bandwidth/MCS, and video bitrate as described in Step 9.

### Fix 6. Robocontrol and actuator path

Run robocontrol from the directory containing `config.toml` with
`RUST_LOG=info`, confirm it binds `0.0.0.0:14550`, confirm `i2cdetect -y 1`
shows `0x40`, check external BEC power, and verify channel mapping in
`config.toml`.

## Preventive recommendations

- Add systemd units for `robocontrol.service` and `gcs_gamepad.service`.
  Example units now exist for both: `robocontrol/scripts/systemd/robocontrol.service`
  and `basetation/scripts/systemd/gcs-gamepad.service` (the latter is a
  user-level unit: the GCS needs the operator's graphical session for the FPV
  window and audio).
  `robocontrol` needs `WorkingDirectory` pointing at its `config.toml`,
  `RUST_LOG=info`, `Restart=on-failure`, and access to `/dev/i2c-1` (supplementary
  `i2c` group). `gcs_gamepad` needs the display/audio environment
  (`DISPLAY`, `XAUTHORITY`, user in `video`, `input`, and `audio` groups),
  `Restart=on-failure`, and `After=wifibroadcast@gs.service`.
- Keep the canonical drone and GS `/etc/wifibroadcast.cfg` files in a repo
  (they live at `wheeli-ng/configs/wifibroadcast-drone.cfg` and
  `wheeli-ng/configs/wifibroadcast-gs.cfg`, F1) and deploy them with a script
  or config management instead of hand edits. A config drift check that
  compares `/etc/wifibroadcast.cfg` against the repo copy catches accidental
  `streams` replacement.
- One-command drift check: `wheeli-ng/scripts/verify-deployment.sh
  --profile drone|gs` runs the pre-flight battery on a deployed host — stream
  inventory (D1), required listeners (Step 3), semantic config drift against
  the reference files (Step 2), `wifi_channel`/`link_domain` (Step 7), and
  keypair hashes with `--known-keys` (Step 8). Run it after every deploy and
  before flight; it is read-only and exits nonzero on any failure.
- Add a startup health check that asserts `wfb-cli` shows the expected stream
  names and `ss` shows the expected listeners on 14550, 5600, 5602, and audio
  ports.
- Record keypair hashes when generated and store them with the deployment
  records. Replacing one key file alone breaks all streams.
- Keep `wifi_channel` and `link_domain` in one shared place and check them in
  the drift test.
- Keep the basestation audio port/payload convention (`5601`, `pt=97`)
  documented and tested against `wheeli-ng` (F2).
- Add a pre-flight check to the GCS: gamepad detected, `wfb-cli` video RX rate
  nonzero, `MAVLinkSender` link state up, and optionally a loopback probe that
  confirms the GS wfb-ng 14550 listener exists.
- Monitor the 500 ms watchdog margin. If the link routinely has gaps near
  500 ms, reduce video bitrate or improve antenna placement; robocontrol's
  latch is the last line of defence.
- Consider having robocontrol send a 1 Hz heartbeat or `STATUSTEXT` back to the
  GCS over the mavlink stream so the GCS can report real link state instead of
  only local send success.

## Planned repository fixes

Status after the F1-F5 work lands:

- **F1 (wheeli-ng) — done** (branch `fix/wfb-reference-config`): complete
  reference profiles ship at `configs/wifibroadcast-drone.cfg` and
  `configs/wifibroadcast-gs.cfg` (note: `configs/`, not `config/` as first
  planned) with video, mavlink, tunnel, and audio entries plus all peer
  sections.
- **F2 (wheeli-ng) — done** (branch `fix/wfb-reference-config`): audio
  reconciled to the basestation convention, GS receive at `127.0.0.1:5601`
  with RTP payload 97 on both audio paths.
- **F3 (robocontrol) — done** (branch `fix/robocontrol-deploy-unit`):
  `scripts/systemd/robocontrol.service` with `WorkingDirectory`, `RUST_LOG`,
  restart policy, and I2C group access; README install steps and the required
  drone peer `connect://127.0.0.1:14550`.
- **F4 (basetation) — done** (branch `docs/link-troubleshooting`):
  `scripts/systemd/gcs-gamepad.service` (a user-level unit; the GCS needs the
  operator's graphical session for the FPV window), the radio-port/peer
  contract recorded in `docs/design.md` section 10, and cross-links between
  `README.md`, `docs/design.md`, and this guide.
- **F5 (all three repos) — done** (wheeli-ng branch
  `fix/wfb-reference-config`): `wheeli-ng/scripts/verify-deployment.sh`
  (`--profile drone|gs`, read-only) checks the stream inventory (D1), the
  required local UDP listeners, semantic drift of `/etc/wifibroadcast.cfg`
  against the F1 reference configs (`--report-diff` for the byte diff),
  `wifi_channel`/`link_domain` equality, and keypair hashes (`--known-keys`
  enables the Step 8 comparison). Failure messages cite this guide's defects
  and steps; exit is nonzero on any failure.
