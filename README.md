# qrcast

**Move a file between two machines using nothing but a screen and a camera.** No network,
no cable, no Bluetooth, no USB. One laptop displays a stream of QR codes; the other one
watches with its webcam and rebuilds the file, byte for byte.

Works for real files — a 100 MB zip takes about 25–30 minutes. Small stuff (keys, configs,
a few MB) is a matter of seconds to a minute or two.

```
   laptop A                                  laptop B
 ┌──────────┐                              ┌──────────┐
 │ ███ ▄▀█  │ ))))       light       ((((  │   ○ cam  │
 │ ▀█▄ █▀▄  │ ──────────────────────────▶  │  73% ███ │
 │ sender   │   fountain-coded QR codes    │ receiver │
 └──────────┘                              └──────────┘
```

---

## Contents

- [Quick start (CLI)](#quick-start-cli)
- [Quick start (web UI, Docker)](#quick-start-web-ui-docker)
- [How fast is it, really](#how-fast-is-it-really)
- [Aiming the camera (this is 90% of it)](#aiming-the-camera-this-is-90-of-it)
- [Profiles](#profiles)
- [All the ways to run it](#all-the-ways-to-run-it)
- [Troubleshooting](#troubleshooting)
- [How it works](#how-it-works)
- [Project layout and the DRY rule](#project-layout-and-the-dry-rule)
- [Limits, and what this is not](#limits-and-what-this-is-not)

---

## Install

```bash
pip install -r requirements.txt      # numpy, zxing-cpp, pillow — that's it
```

Optional: `pip install opencv-python` (only if you want `receiver.py --camera` instead of
the web UI or an ffmpeg pipe).

## Quick start (CLI)

**First, prove it works on one machine** — no screen, no camera, nothing to aim. This runs
the sender, a simulated webcam (blur, noise, downscale, a bit of rotation) and the receiver
in one process:

```bash
python sender.py myfile.zip --selftest --out check.zip
cmp myfile.zip check.zip && echo identical
```

**Then do it for real.** On the sending laptop:

```bash
python sender.py myfile.zip                  # opens a fullscreen QR player in your browser
```

On the receiving laptop:

```bash
# zero extra dependencies: let ffmpeg do the capturing
ffmpeg -f v4l2 -video_size 1280x720 -i /dev/video0 -pix_fmt gray -f rawvideo - \
  | python receiver.py --stdin-raw 1280x720 --out got.zip

# or, with opencv installed and a preview window:
python receiver.py --camera 0 --preview --out got.zip
```

macOS ffmpeg: `-f avfoundation -i "0"` · Windows: `-f dshow -i video="Integrated Camera"`.

Point the camera at the sender's screen, press **Fullscreen** on the sender, and wait. The
receiver prints a progress bar and an ETA, verifies SHA-256, and writes the file. The sender
loops forever — stop it (Ctrl-C) once the receiver says `DONE`. Nothing is ever sent back to
the sender.

## Quick start (web UI, Docker)

The browser is a much better GUI here: it already has a fullscreen canvas and a camera API.

```bash
docker compose up --build        # on BOTH laptops
```

Then open **http://localhost:8770** on each:

| sending laptop | receiving laptop |
|---|---|
| **Send** tab → pick the file → *Start sending* → *Fullscreen* | **Receive** tab → *Start camera* → point it at the other screen |

The finished file appears as a **download button** in the browser, and is also written to
`./downloads/` on the receiving machine (`mkdir -p downloads` first if you want that; if the
mount is not writable the download button still works — a half-hour transfer is never lost to
a permissions problem).

The receiver figures out the sender's layout (single code or 2×2 tiles) on its own; there is
nothing to configure on the receiving side.

> **Use `localhost`, not the LAN IP.** Browsers only hand out the camera on a "secure
> origin", and `http://localhost` counts as one. (There is no network between the two
> laptops anyway — each browser talks only to its own container. The data crosses as light.)

Camera access belongs to the *browser*, not the container, so there is no device to pass
through: the same compose file works on Linux, macOS and Windows.

## How fast is it, really

Measured, not estimated — every number below came out of this repo on this hardware
(`sender.py --selftest` and the HTTP API driven by a simulated 1080p camera):

| | per frame | at 12 fps | 100 MB zip | 5 MB file |
|---|---|---|---|---|
| `turbo` (2×2 tiles of v27) | 5,772 B | **~68 KB/s** | **~28 min** | ~75 s |
| `fast` (one v40 code) | 2,931 B | ~34 KB/s | ~52 min | ~2.5 min |
| `balanced` (one v28) | 1,506 B | ~15 KB/s | ~2 h | ~6 min |
| `safe` (one v18, ECC M) | 538 B | ~4 KB/s | ~7 h | ~20 min |

Fountain overhead on top: **1.01×** at 10% frame loss on a 100 MB file (i.e. losses are
essentially free — see [How it works](#how-it-works)). CPU is not the limit: one core
encodes 41 turbo frames/s and decodes 65/s, against a 12 fps display.

**This is the physics, not an implementation bug.** A QR code holds at most 2,953 bytes, a
camera needs ~4 camera-pixels per QR module to read one, and a webcam gives you ~1080 pixels
across. Multiply it out and a screen is a ~70 KB/s link. If you need 1 GB, use a USB stick.

## Aiming the camera (this is 90% of it)

Everything that matters is **camera pixels per QR module**. Below ~3.5 nothing decodes;
above ~4 it just works. So:

1. **Press Fullscreen on the sender.** Not optional — it is worth 25–50% of the throughput,
   because the codes are drawn at an integer number of pixels per module and fullscreen buys
   a bigger integer.
2. **Fill the receiver's frame with the sender's screen.** Get close (30–50 cm), square-on.
   If the QR occupies half the camera frame, you have thrown away 75% of your pixels.
3. **Focus.** Most laptop webcams are fixed-focus with a ~30 cm near limit. If the image is
   soft, back off slightly rather than pushing closer.
4. **Kill reflections**, turn the sender's brightness up, and turn off night-light/auto-
   brightness. Don't hand-hold either laptop.
5. The receiver prints **`% of camera frames usable`**. Above ~80% you are in good shape;
   below 50% it tells you so, and you should fix the aim or drop a profile.

## Profiles

```bash
python sender.py file.zip --profile turbo      # fastest; wants a filled 1080p frame
python sender.py file.zip                      # fast (default); safe on any webcam
python sender.py file.zip --profile balanced   # forgiving
python sender.py file.zip --profile safe       # phone camera, bad light, long range
```

| profile | symbols/frame | modules across | needs ≥ this many camera px | bytes/frame |
|---|---|---|---|---|
| `turbo` | 2×2 of v27 | 266 | ~1050 | 5,772 |
| `fast` | 1 of v40 | 185 | ~740 | 2,931 |
| `balanced` | 1 of v28 | 137 | ~550 | 1,506 |
| `safe` | 1 of v18 (ECC M) | 97 | ~390 | 538 |

Override anything: `--version 30 --grid 2 --fps 15 --ecc L`. Check a guess before you trust
it with `--selftest`, which tells you whether it decodes and at what overhead. (That is how
the profiles above were chosen: tiles decode 100% at 3.7 px/module and **0% at 3.4** — the
cliff really is that sharp.)

## All the ways to run it

**Sender**

```bash
python sender.py f.zip                       # browser player (default)
python sender.py f.zip --frames out/         # headless: write PNG frames
python sender.py f.zip --selftest            # no screen, no camera: verify locally
python sender.py f.zip --frames out/ && ffmpeg -framerate 12 -i out/frame_%06d.png qr.mp4
```

**Receiver** — pick whichever input you have; all of them end with a verified file. You never
have to tell it which profile the sender used: it works that out from what it sees.

```bash
python receiver.py --camera 0 --out got.zip            # webcam (needs opencv)
python receiver.py --stdin-raw 1280x720 --out got.zip  # raw frames from ffmpeg (no deps)
python receiver.py --images caps/ --out got.zip         # photos/frames already on disk
python receiver.py --watch caps/ --out got.zip          # …and keep waiting for more
```

Phone as the camera: film the sender's screen, then
`ffmpeg -i video.mp4 -vf fps=15 caps/%05d.png && python receiver.py --images caps/ --out got.zip`.

**Interrupted?** Just run the same receiver command again. Every symbol it received is
appended to `got.zip.qrlog`, and the fountain stream is keyed off the file's hash, so a
restart (of either side) picks up exactly where it left off.

## Troubleshooting

| symptom | what it means |
|---|---|
| `nothing decoded` | The screen is not filling the frame, or is out of focus, or the sender is not fullscreen. Try `--profile safe` to confirm the link works at all, then work back up. |
| progress crawls, `<50% of frames usable` | Too few camera pixels per module. Get closer, go fullscreen, or drop one profile. |
| progress hits 99% and sits there | Normal for the last second or two: a fountain decodes in an avalanche at the end. If it sits for longer, the camera stopped seeing new symbols. |
| `decoded 0 blocks` but symbols are arriving | Also normal. Blocks only pop out near the end; watch the symbol counter, not the block counter. |
| browser won't give the camera | You opened the LAN IP, not `localhost`. Browsers require a secure origin. |
| `SHA-256 mismatch` | Should be impossible; it means two different senders were in frame. Delete the `.qrlog` and retry. |
| receiver can't keep up (CPU) | `--skip 1` decodes every other frame, or use a lighter profile. |

## How it works

**One way, no handshake, no ACK.** The sender loops out *fountain-coded* symbols forever and
never waits for anything. The receiver takes whatever it can read and stops when it has
enough. There is no back channel, no retransmission request, no protocol state to get stuck
in — and nothing to go wrong when a frame is blurred, torn or missed.

That is the whole trick, and it is why this is fast. The obvious design — "show a code, wait
for the receiver to flash an acknowledgement, show the next" — pays a 300–600 ms camera round
trip **per frame** and caps you at 2–3 frames/s. Dropping the ACK is worth 5×.

**Fountain coding (LT).** The file is cut into `k` blocks of 2,931 bytes (one QR's worth).
Each symbol is a random XOR of a handful of blocks, and which blocks it used is derivable
from its sequence number alone — so the symbol carries no block list, and the sender can
generate unlimited distinct symbols. The receiver peels them (belief propagation) and
recovers all `k` blocks once it has collected about `1.02 × k` of them, *no matter which ones
it missed*. Measured on a 100 MB file with 10% of frames dropped: **1.01× overhead**.

> I tried the obvious alternative first — send every block once, then repair — and it is
> *much* worse: finishing the last few blocks degenerates into coupon-collecting (1.53×
> overhead at 5% loss), because without a back channel the sender cannot know which blocks
> the camera actually missed. The fountain makes that question irrelevant.

**Tiling.** A single QR symbol is hard-capped at 2,953 bytes. Showing a 2×2 grid of smaller
symbols breaks that ceiling — frame payload then scales with *screen area* — and a torn frame
still delivers the tiles that survived. Each tile is independent, with its own CRC.

**Integrity.** CRC32 per symbol (throws away torn or garbled tiles before they can poison
the decoder) and SHA-256 over the whole file at the end. The receiver refuses to write a file
that does not match.

**Metadata** (name, size, hash) rides in its own symbol kind, re-sent every 60 symbols, so
the receiver knows what it is receiving within the first second.

## Project layout and the DRY rule

```
qrcast.py      the protocol. fountain codec + QR encode/decode + framing + camera model.
               THE ONLY PLACE ANY OF THAT EXISTS.
sender.py      CLI sender    → imports qrcast
receiver.py    CLI receiver  → imports qrcast
server.py      web backend   → imports qrcast  (stdlib http.server; no framework)
web/           the frontend: index.html + app.js + style.css, plain JS, no build step
Dockerfile     python:3.12-slim + three pip packages
docker-compose.yml
```

Two rules keep it honest:

1. **The CLI and the backend share one codec.** `server.py` does not re-implement anything;
   it is ~250 lines of routing over `qrcast.py`. `sender.py --display browser` even *reuses
   server.py* as its display, rather than shipping a second player.
2. **The browser contains no codec at all.** It is a dumb screen and a dumb camera:
   - *sending*: it fetches `/api/frame`, which returns the QR **module bitmaps** (1 bit per
     module, ~4 KB) and blits them to a canvas. No JS QR encoder exists in this project.
   - *receiving*: it POSTs the camera frame's raw grayscale bytes to `/api/feed` and gets
     progress back. Python decodes. The reply doubles as back-pressure — the browser only
     sends the next frame when the last one is in, so a slow machine drops frames instead of
     queueing them, and dropped frames cost a fountain nothing.

   Decoding in the browser (`BarcodeDetector`) was the alternative. It only exists on some
   engines, it returns *text* (so binary payloads need a base-45 wrapper and lose capacity),
   and it would mean a second implementation of the protocol in JavaScript. Shipping raw
   pixels over localhost costs about a millisecond. One codec is worth far more.

## Limits, and what this is not

- **Speed is bounded by optics**, not code: ~70 KB/s at best. 100 MB ≈ half an hour.
- **RAM**: the receiver holds the whole file plus the decoder's working set — budget ~1 GB
  for a 100 MB transfer (it peaked at 894 MB here). The sender needs ~2× the file size.
- **The screen is a broadcast channel.** Anyone who can see it — or photograph it — gets the
  data. If it is secret, encrypt the file before sending (`gpg -c file.zip`); qrcast
  deliberately does not pretend to do confidentiality for you.
- **No error-free guarantee from the camera**: the guarantee comes from SHA-256. If the file
  is wrong, qrcast tells you instead of writing it.
- Tested against a *simulated* camera (defocus, sensor noise, downscale, rotation) at up to
  100 MB, plus the real HTTP path end to end. Real webcams add auto-exposure hunting and
  rolling-shutter tearing; the fountain absorbs both by design, but your mileage on the
  `turbo` profile will depend on your camera.

---

MIT. Built for the fun of it; use it when the sneakernet is out of socks.
