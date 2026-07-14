#!/usr/bin/env python3
"""
receiver.py — point a camera at the sender's screen and get the file back.

    pip install numpy zxing-cpp pillow

Pick whichever input you have. All of them end with a byte-identical, SHA-256-verified file.

  1. Webcam, zero extra dependencies — pipe raw frames in from ffmpeg:
       ffmpeg -f v4l2 -video_size 1280x720 -i /dev/video0 -pix_fmt gray -f rawvideo - \
         | python receiver.py --stdin-raw 1280x720 --out got.zip
     (macOS: -f avfoundation -i "0"    Windows: -f dshow -i video="Integrated Camera")

  2. Webcam via OpenCV (nicer: shows a live preview window):
       pip install opencv-python
       python receiver.py --camera 0 --out got.zip

  3. Images on disk — e.g. frames you pulled off a phone video with ffmpeg, or a folder
     some other tool is filling in; it keeps watching until the file is complete:
       python receiver.py --images caps/ --out got.zip
       python receiver.py --watch caps/ --out got.zip

  4. Or just use the web UI (server.py), which uses the browser's camera.

Nothing is sent back to the sender. The sender loops forever; you stop it when this says
DONE. If progress stalls, move closer / steady the laptops / ask the sender for a lower
profile -- the receiver tells you which of those it is.
"""
from __future__ import annotations

import argparse
import struct
import sys
import time
from pathlib import Path

import numpy as np

import qrcast


# ------------------------------------------------------------------ resume / checkpoint
class SymbolLog:
    """Append every new symbol to <out>.qrlog, so a 20-minute transfer survives a Ctrl-C.

    Why log the *symbols* and not the decoded blocks: in a fountain, a half-collected
    transfer has decoded almost nothing (peeling avalanches only at the very end), so
    checkpointing blocks saves nothing. The symbols, replayed into a fresh decoder, are
    worth exactly what they were worth the first time.

    It works across sender restarts too, because the fountain stream is keyed off the
    file's hash rather than a random session id -- the same file always produces the same
    symbol stream.

        header: b"QRLOG1" | stream u16 | k u32 | blk u16
        record: sym_id u32 | blk bytes
    """

    MAGIC = b"QRLOG1"
    HEAD = struct.Struct(">6sHIH")
    REC = struct.Struct(">I")

    def __init__(self, out: Path) -> None:
        self.path = out.with_suffix(out.suffix + ".qrlog")
        self.fh = None
        self.replayed = 0

    def replay(self, rx: "qrcast.ReceiverSession") -> int:
        """Feed whatever we saved last time back into the decoder."""
        if not self.path.exists() or self.path.stat().st_size < self.HEAD.size:
            return 0
        raw = self.path.read_bytes()
        magic, stream, k, blk = self.HEAD.unpack(raw[: self.HEAD.size])
        if magic != self.MAGIC:
            return 0
        rec = self.REC.size + blk
        body = raw[self.HEAD.size :]
        n = len(body) // rec
        rx.stream = stream
        rx.decoder = qrcast.Decoder(k, blk, stream)
        for i in range(n):
            off = i * rec
            sym_id, = self.REC.unpack(body[off : off + self.REC.size])
            rx.decoder.add(sym_id, body[off + self.REC.size : off + rec])
        self.replayed = n
        if n:
            print(f"  resuming: replayed {n} saved symbols "
                  f"({rx.decoder.n_have}/{k} blocks already decoded)")
        return n

    def note(self, rx: "qrcast.ReceiverSession", sym_id: int, payload: bytes) -> None:
        if self.fh is None:
            d = rx.decoder
            fresh = not self.path.exists() or self.path.stat().st_size == 0
            self.fh = open(self.path, "r+b" if not fresh else "wb")
            if fresh:
                self.fh.write(self.HEAD.pack(self.MAGIC, rx.stream or 0, d.k, d.blk))
            else:
                self.fh.seek(0, 2)
        self.fh.write(self.REC.pack(sym_id) + payload)

    def flush(self) -> None:
        if self.fh:
            self.fh.flush()

    def cleanup(self) -> None:
        if self.fh:
            self.fh.close()
            self.fh = None
        self.path.unlink(missing_ok=True)


# ----------------------------------------------------------------------------- progress
class Progress:
    def __init__(self) -> None:
        self.t0 = time.perf_counter()
        self.last = 0.0

    def show(self, rx: qrcast.ReceiverSession, frames: int, force: bool = False) -> None:
        now = time.perf_counter()
        if not force and now - self.last < 0.25:
            return
        self.last = now
        el = max(1e-6, now - self.t0)
        st = rx.stats()
        k = st["blocks_total"] or 0
        new = st.get("symbols_new", 0)
        rate = new / el
        eta = (k * 1.05 - new) / rate if rate > 0.5 and k else float("inf")
        name = st.get("name", "?")
        size = qrcast.human(st["size"]) if "size" in st else "?"
        bar = int(st["progress"] * 28)
        print(f"\r  [{'#' * bar}{'.' * (28 - bar)}] {st['progress']*100:5.1f}% "
              f"{name} {size} | {new}/{k} sym | {frames/el:4.1f} fps in, "
              f"{rate:5.1f} sym/s | ETA {eta/60:4.1f} min" + " " * 4, end="", flush=True)

    def done(self, rx: qrcast.ReceiverSession, frames: int, out: Path) -> None:
        el = time.perf_counter() - self.t0
        st = rx.stats()
        print()
        print(f"  DONE  {out} ({qrcast.human(st['size'])}) — SHA-256 verified")
        print(f"  {el:.0f}s, {frames} camera frames, {st['symbols_new']} distinct symbols "
              f"for {st['blocks_total']} blocks ({st['overhead']}x overhead, "
              f"{st.get('duplicates', 0)} duplicate captures)")
        print(f"  effective rate: {st['size']/el/1024:.1f} KB/s")
        if st["frames_seen"]:
            hit = st["frames_with_data"] / st["frames_seen"]
            print(f"  {hit*100:.0f}% of camera frames yielded at least one symbol"
                  + ("" if hit > 0.6 else "  <- low: get closer / steadier, or use a lower profile"))


# -------------------------------------------------------------------------- frame feeds
def feed_images(paths_iter, rx, prog, args):
    from PIL import Image
    frames = 0
    for p in paths_iter:
        img = np.asarray(Image.open(p).convert("L"))
        rx.feed_frame(img)
        frames += 1
        prog.show(rx, frames)
        if rx.ready:
            break
    return frames


def iter_dir(d: Path, watch: bool):
    """Yield image files, optionally waiting for new ones to appear."""
    seen: set[Path] = set()
    while True:
        new = sorted(p for p in d.iterdir()
                     if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".bmp"} and p not in seen)
        for p in new:
            seen.add(p)
            yield p
        if not watch:
            return
        time.sleep(0.2)


def feed_stdin_raw(rx, prog, args):
    """Raw grayscale frames on stdin: the zero-dependency camera path (ffmpeg does the
    capturing, we do the decoding)."""
    w, h = (int(x) for x in args.stdin_raw.lower().split("x"))
    n = w * h
    frames = 0
    stream = sys.stdin.buffer
    while not rx.ready:
        buf = stream.read(n)
        if len(buf) < n:
            break
        frames += 1
        if args.skip and frames % (args.skip + 1):
            continue
        rx.feed_frame(np.frombuffer(buf, np.uint8).reshape(h, w))
        prog.show(rx, frames)
    return frames


def feed_camera(rx, prog, args):
    try:
        import cv2
    except ImportError:
        sys.exit("--camera needs opencv:  pip install opencv-python\n"
                 "(or use the ffmpeg pipe:  see --stdin-raw in the docstring)")
    cap = cv2.VideoCapture(args.camera)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, args.cam_width)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, args.cam_height)
    if not cap.isOpened():
        sys.exit(f"cannot open camera {args.camera}")
    print(f"  camera {args.camera} at "
          f"{int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))}x{int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))}"
          f"{' (preview window: press q to stop)' if args.preview else ''}")
    frames = 0
    try:
        while not rx.ready:
            ok, frame = cap.read()
            if not ok:
                break
            frames += 1
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            rx.feed_frame(gray)
            prog.show(rx, frames)
            if args.preview:
                cv2.imshow("qrcast receiver (q to quit)", frame)
                if cv2.waitKey(1) & 0xFF == ord("q"):
                    break
    finally:
        cap.release()
        if args.preview:
            cv2.destroyAllWindows()
    return frames


# -------------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(
        description="Receive a file from QR codes on another laptop's screen.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    src = ap.add_argument_group("where the frames come from (pick one)")
    src.add_argument("--camera", type=int, metavar="INDEX", help="webcam via OpenCV")
    src.add_argument("--stdin-raw", metavar="WxH", help="raw grayscale frames on stdin (ffmpeg)")
    src.add_argument("--images", metavar="DIR", help="decode the images already in DIR")
    src.add_argument("--watch", metavar="DIR", help="decode DIR and keep waiting for more")

    ap.add_argument("--out", default="received.bin", help="where to write the finished file")
    ap.add_argument("--grid", type=int, default=0,
                    help="override the tiles-per-frame hint (0 = detect it automatically)")
    ap.add_argument("--no-resume", action="store_true", help="do not keep/reuse a .part file")
    ap.add_argument("--skip", type=int, default=0,
                    help="decode only every (N+1)th frame -- use if the CPU can't keep up")
    ap.add_argument("--cam-width", type=int, default=1280)
    ap.add_argument("--cam-height", type=int, default=720)
    ap.add_argument("--preview", action="store_true", help="--camera: show a preview window")

    args = ap.parse_args()
    if sum(map(bool, (args.camera is not None, args.stdin_raw, args.images, args.watch))) != 1:
        ap.error("choose exactly one of --camera / --stdin-raw / --images / --watch")

    out = Path(args.out)
    rx = qrcast.ReceiverSession(grid_hint=max(1, args.grid))   # 0 -> 1, then auto-upgraded
    log = None
    if not args.no_resume:
        log = SymbolLog(out)
        log.replay(rx)
        rx.on_symbol = lambda sess, sid, payload: log.note(sess, sid, payload)
    prog = Progress()

    print("\nqrcast receiver — waiting for symbols (Ctrl-C to stop)\n")
    frames = 0
    try:
        if args.camera is not None:
            frames = feed_camera(rx, prog, args)
        elif args.stdin_raw:
            frames = feed_stdin_raw(rx, prog, args)
        else:
            d = Path(args.images or args.watch)
            if not d.is_dir():
                sys.exit(f"no such directory: {d}")
            frames = feed_images(iter_dir(d, watch=bool(args.watch)), rx, prog, args)
    except KeyboardInterrupt:
        print("\n  interrupted.")

    if not rx.ready:
        st = rx.stats()
        print()
        if not st["symbols_decoded"]:
            print("  nothing decoded. Is the sender's screen in frame, in focus, and filling it?")
        else:
            if log:
                log.flush()
            print(f"  incomplete: {st.get('symbols_new', 0)}/{st['blocks_total']} symbols.")
            print("  Run the same command again to pick up where this left off"
                  if log else "  (drop --no-resume next time and it can be resumed)")
        return 1

    data = rx.file_bytes()                      # raises if the SHA-256 does not match
    out.write_bytes(data)
    if log:
        log.cleanup()
    prog.done(rx, frames, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
