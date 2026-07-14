#!/usr/bin/env python3
"""
sender.py — show a file as a stream of QR codes so another laptop's camera can read it.

No network, no cable. Put the two laptops face to face, run this on the sending one,
run receiver.py on the other, and wait.

    pip install numpy zxing-cpp pillow

    # 1. The usual way: a fullscreen player in your browser (no GUI toolkit needed).
    python sender.py file.zip

    # 2. Headless: write the frames as PNGs (then display them however you like).
    python sender.py file.zip --frames out/ --max-frames 300

    # 3. Prove the whole chain works on this machine alone, through a simulated camera.
    python sender.py file.zip --selftest

The sender never stops and never waits for anything: it loops out fountain-coded symbols
forever. Stop it (Ctrl-C) when the receiver says it is done. That is the whole protocol.
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
import webbrowser
from pathlib import Path

import qrcast


# ----------------------------------------------------------------------------- helpers
def build_session(args) -> qrcast.SenderSession:
    path = Path(args.file)
    if not path.is_file():
        sys.exit(f"no such file: {path}")
    data = path.read_bytes()
    profile = qrcast.PROFILES[args.profile]
    if args.version:
        profile = qrcast.Profile(profile.name, args.version, args.ecc or profile.ecc,
                                 args.grid or profile.grid, args.fps or profile.fps,
                                 "custom")
    elif args.grid or args.fps or args.ecc:
        profile = qrcast.Profile(profile.name, profile.version, args.ecc or profile.ecc,
                                 args.grid or profile.grid, args.fps or profile.fps,
                                 profile.note)
    tx = qrcast.SenderSession.from_bytes(data, path.name, profile,
                                         screen_px=args.screen, compress=args.compress)
    report_plan(tx, path, data)
    return tx


def report_plan(tx: qrcast.SenderSession, path: Path, data: bytes) -> None:
    p = tx.profile
    info = qrcast.plan(p, len(data), tx.screen_px)
    one_pass = info["one_pass_seconds"]
    print(f"  file        {path.name}  ({qrcast.human(len(data))})")
    print(f"  profile     {p.name}: {info['qr']} @ {p.fps} fps"
          f"{'  [zlib]' if tx.manifest.flags & qrcast.Manifest.ZLIB else ''}")
    print(f"  symbols     {tx.k} blocks of {tx.blk} B  ->  {qrcast.human(info['bytes_per_frame'])}/frame")
    print(f"  throughput  ~{info['throughput_KBps']} KB/s  ->  one full pass in "
          f"{one_pass/60:.1f} min (expect ~1.1 passes)")
    print(f"  camera      the sender's screen must fill >= {info['min_camera_px_across']} px "
          f"of the receiver's camera frame ({info['modules_across']} QR modules across)")
    print()


# ------------------------------------------------------------------- mode: selftest
def mode_selftest(tx: qrcast.SenderSession, args) -> int:
    """Run the sender and a receiver in one process, through a simulated camera.
    This is the fastest way to check a profile before trusting it with real laptops."""
    import numpy as np

    rx = qrcast.ReceiverSession(grid_hint=tx.profile.grid)
    rng = np.random.default_rng(1)
    t0 = time.perf_counter()
    frames = 0
    limit = args.max_frames or 10 ** 9
    while not rx.ready and frames < limit:
        screen = tx.next_frame_image()
        cap = qrcast.simulate_capture(screen, scale=args.sim_scale, blur=args.sim_blur,
                                      noise=args.sim_noise, rotate=args.sim_rotate, rng=rng)
        rx.feed_frame(cap)
        frames += 1
        if frames % 20 == 0 or rx.ready:
            el = time.perf_counter() - t0
            st = rx.stats()
            print(f"\r  frame {frames:5d} | captured {st['symbols_decoded']:6d} symbols "
                  f"({st.get('duplicates', 0)} dup) | decoded {st['blocks_have']}/{st['blocks_total'] or tx.k} "
                  f"blocks | {st['progress']*100:5.1f}% | {frames/el:4.1f} fps(sim)", end="", flush=True)
    print()
    if not rx.ready:
        print("  FAILED: the simulated camera could not recover the file. "
              "Try a lower profile (--profile balanced) or a gentler channel.")
        return 1
    out = rx.file_bytes()
    el = time.perf_counter() - t0
    st = rx.stats()
    print(f"  OK: {qrcast.human(len(out))} recovered, SHA-256 verified.")
    print(f"  {frames} frames displayed, {st['symbols_new']} distinct symbols for "
          f"{st['blocks_total']} blocks -> {st['overhead']}x overhead, "
          f"{st['symbols_decoded']/max(1,frames):.2f} symbols/frame decoded")
    print(f"  simulated link: {len(out)/el/1024:.0f} KB/s at {frames/el:.1f} fps")
    if args.out:
        Path(args.out).write_bytes(out)
        print(f"  wrote {args.out}")
    return 0


# --------------------------------------------------------------------- mode: frames
def mode_frames(tx: qrcast.SenderSession, args) -> int:
    """Write PNG frames to a directory (headless). Display them with anything you like --
    an image viewer in slideshow mode, a browser, ffmpeg into a video, whatever."""
    from PIL import Image

    out = Path(args.frames)
    out.mkdir(parents=True, exist_ok=True)
    n = args.max_frames or tx.frames_for_one_pass
    for i in range(n):
        Image.fromarray(tx.next_frame_image()).save(out / f"frame_{i:06d}.png")
        if i % 20 == 0:
            print(f"\r  rendering {i+1}/{n} frames…", end="", flush=True)
    print(f"\r  wrote {n} frames to {out}/ ({tx.profile.fps} fps is the intended rate)")
    print(f"  tip: ffmpeg -framerate {tx.profile.fps} -i {out}/frame_%06d.png -pix_fmt yuv420p qr.mp4")
    return 0


# -------------------------------------------------------------------- mode: browser
def mode_browser(tx: qrcast.SenderSession, args) -> int:
    """Serve the frames to a local page that displays them fullscreen.

    The browser is the display: no Tk, no Qt, no OpenCV. It is the same HTTP contract the
    web UI uses (server.py), so there is one display implementation, not two.
    """
    import server  # reuse the backend, rather than writing a second one

    sess = server.Session(tx=tx, name=tx.manifest.name)
    server.SESSIONS[sess.id] = sess
    httpd = server.make_server(args.host, args.port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    url = f"http://{args.host}:{args.port}/#send={sess.id}"
    print(f"  display     {url}")
    print("  open that page and press 'Fullscreen'. Point the other laptop's camera at it.")
    print("  stop        Ctrl-C (the receiver tells you when it has the whole file)\n")
    if not args.no_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        while True:
            time.sleep(1)
            st = sess.stats()
            print(f"\r  frames served {st['frames']:6d} | symbols {st['symbols']:7d} | "
                  f"{st['fps']:4.1f} fps | {st['kbps']:6.1f} KB/s", end="", flush=True)
    except KeyboardInterrupt:
        print("\n  stopped.")
    return 0


# -------------------------------------------------------------------------------- CLI
def main() -> int:
    ap = argparse.ArgumentParser(
        description="Transmit a file as fountain-coded QR codes on screen.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("file", help="the file to send (a .zip, or anything else)")
    ap.add_argument("--profile", default=qrcast.DEFAULT_PROFILE, choices=list(qrcast.PROFILES),
                    help="density vs robustness: " + ", ".join(
                        f"{n}={p.note}" for n, p in qrcast.PROFILES.items()))
    ap.add_argument("--version", type=int, help="override QR version (1-40)")
    ap.add_argument("--ecc", choices=list("LMQH"), help="override error correction")
    ap.add_argument("--grid", type=int, help="override tiles per frame (N x N)")
    ap.add_argument("--fps", type=int, help="override frames per second")
    ap.add_argument("--screen", type=int, default=1200, help="rendered frame size in px")
    ap.add_argument("--compress", default="auto", choices=["auto", "on", "off"],
                    help="zlib the payload (auto = only if it actually helps; zips: no)")

    g = ap.add_argument_group("display mode")
    g.add_argument("--frames", metavar="DIR", help="headless: write PNG frames here")
    g.add_argument("--max-frames", type=int, help="stop after this many frames")
    g.add_argument("--selftest", action="store_true",
                   help="no screen, no camera: verify the whole chain locally")
    g.add_argument("--out", help="selftest: write the recovered file here")
    g.add_argument("--host", default="127.0.0.1")
    g.add_argument("--port", type=int, default=8770)
    g.add_argument("--no-open", action="store_true", help="do not launch a browser")

    s = ap.add_argument_group("selftest camera model")
    s.add_argument("--sim-scale", type=float, default=0.55,
                   help="how much of the camera frame the screen fills")
    s.add_argument("--sim-blur", type=float, default=1.2)
    s.add_argument("--sim-noise", type=float, default=8.0)
    s.add_argument("--sim-rotate", type=float, default=1.5)

    args = ap.parse_args()
    print("\nqrcast sender")
    tx = build_session(args)

    if args.selftest:
        return mode_selftest(tx, args)
    if args.frames:
        return mode_frames(tx, args)
    return mode_browser(tx, args)


if __name__ == "__main__":
    sys.exit(main())
