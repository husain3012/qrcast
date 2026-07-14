#!/usr/bin/env python3
"""
server.py — the web UI's backend, and the CLI sender's display server. Same code, one copy.

    python server.py                 # http://127.0.0.1:8770
    docker compose up                # same thing, in a container

Stdlib only (http.server + ThreadingHTTPServer): no FastAPI, no websockets, no uvicorn.
Everything it knows about QR codes and fountain codes it imports from qrcast.py -- the
browser holds no codec at all:

  * SEND: the page POSTs the file, then pulls one frame at a time from /api/frame and
    blits it to a <canvas>. The wire carries QR *module bitmaps* (1 bit per module, ~4 KB),
    not pixels and not a JS QR encoder. One encoder in the project, not two.

  * RECEIVE: the page grabs camera frames, hands the raw grayscale pixels to /api/feed,
    and the server decodes + peels them with the exact same code the CLI uses. The reply
    carries the progress, which doubles as back-pressure: the browser only sends the next
    frame once the last one is in, so a slow machine drops frames instead of piling up.
    Dropped frames cost nothing -- that is the whole point of a fountain.

Why decode server-side rather than in the browser? The browser's BarcodeDetector exists
only on some engines, returns *text* (so binary payloads need a base45-ish wrapper and lose
capacity), and would mean a second implementation of the protocol in JS. Raw pixels over
localhost cost ~1 ms; keeping one codec is worth far more than that.
"""
from __future__ import annotations

import json
import mimetypes
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

import qrcast

WEB = Path(__file__).parent / "web"
DATA = Path(os.environ.get("QRCAST_DATA", "/data" if Path("/data").is_dir() else "./downloads"))
MAX_UPLOAD = int(os.environ.get("QRCAST_MAX_UPLOAD", 256 * 1024 * 1024))


# =========================================================================== sessions
@dataclass
class Session:
    tx: qrcast.SenderSession | None = None
    rx: qrcast.ReceiverSession | None = None
    name: str = ""
    id: str = field(default_factory=lambda: secrets.token_hex(4))
    created: float = field(default_factory=time.time)
    frames: int = 0
    symbols: int = 0
    t_first: float = 0.0
    out_path: Path | None = None
    data: bytes | None = None          # the finished file, always kept here
    lock: threading.Lock = field(default_factory=threading.Lock)

    # -- sender ------------------------------------------------------------------
    def next_frame_blob(self) -> bytes:
        with self.lock:
            syms = self.tx.next_frame_symbols()
            self.frames += 1
            self.symbols += len(syms)
            if not self.t_first:
                self.t_first = time.time()
        return qrcast.pack_frame_for_browser(syms)

    def stats(self) -> dict:
        el = max(1e-6, time.time() - (self.t_first or time.time()))
        if self.tx:
            return {
                "role": "send", "id": self.id, "name": self.name,
                "size": self.tx.manifest.size, "blocks": self.tx.k, "block_bytes": self.tx.blk,
                "grid": self.tx.profile.grid, "fps": round(self.frames / el, 1),
                "profile": self.tx.profile.name, "qr": f"v{self.tx.profile.version}-{self.tx.profile.ecc}",
                "frames": self.frames, "symbols": self.symbols,
                "bytes_per_frame": self.tx.bytes_per_frame,
                "kbps": round(self.symbols * self.tx.blk / el / 1024, 1),
                "pass_pct": round(100 * min(1.0, self.symbols / max(1, self.tx.k)), 1),
                "one_pass_s": round(self.tx.frames_for_one_pass / self.tx.profile.fps),
                "target_fps": self.tx.profile.fps,
            }
        d = {"role": "recv", "id": self.id, "frames": self.frames}
        d.update(self.rx.stats() if self.rx else {})
        if self.rx and self.rx.ready:
            d["download"] = f"/api/download?s={self.id}"
        return d

    # -- receiver ----------------------------------------------------------------
    def feed(self, gray: np.ndarray, grid: int) -> dict:
        with self.lock:
            if self.rx is None:
                self.rx = qrcast.ReceiverSession(grid_hint=grid)
            # grid is only a floor: feed_frame() raises it by itself once it sees a tiled
            # frame, so never write a smaller value back over what it worked out.
            self.rx.grid_hint = max(self.rx.grid_hint, grid)
            self.rx.feed_frame(gray)
            self.frames += 1
            if not self.t_first:
                self.t_first = time.time()
            if self.rx.ready and self.out_path is None:
                self._finish()
        return self.stats()

    def _finish(self) -> None:
        self.data = self.rx.file_bytes()                  # verifies SHA-256, or raises
        name = Path(self.rx.manifest.name or "received.bin").name
        # Try to drop it in the downloads folder too, but a read-only or wrongly-owned
        # mount must not lose a transfer that took half an hour: the browser download
        # below is served straight from memory either way.
        try:
            DATA.mkdir(parents=True, exist_ok=True)
            path = DATA / name
            i = 1
            while path.exists():
                path = DATA / f"{Path(name).stem}({i}){Path(name).suffix}"
                i += 1
            path.write_bytes(self.data)
            self.out_path = path
        except OSError as e:
            print(f"[warn] could not write to {DATA}: {e}. "
                  f"The file is complete -- use the download button.")


SESSIONS: dict[str, Session] = {}


# ============================================================================ routing
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"          # keep-alive: one TCP connection for every frame
    server_version = "qrcast"

    def log_message(self, *a) -> None:     # quiet: this runs at 10-30 req/s
        pass

    # -- helpers -----------------------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _err(self, code: int, msg: str) -> None:
        self._json({"error": msg}, code)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_UPLOAD:
            raise ValueError(f"body too large ({n} bytes)")
        buf = bytearray()
        while len(buf) < n:                  # rfile.read can come back short
            chunk = self.rfile.read(min(1 << 20, n - len(buf)))
            if not chunk:
                break
            buf += chunk
        return bytes(buf)

    def _session(self, q) -> Session:
        sid = (q.get("s") or [""])[0]
        s = SESSIONS.get(sid)
        if s is None:
            raise KeyError("unknown session")
        return s

    # -- GET ---------------------------------------------------------------------
    def do_GET(self) -> None:
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/api/frame":
                s = self._session(q)
                if not s.tx:
                    return self._err(400, "not a send session")
                blob = s.next_frame_blob()
                return self._send(200, blob, "application/octet-stream",
                                  {"X-Frame-Index": str(s.frames)})
            if u.path == "/api/status":
                s = self._session(q)
                return self._json(s.stats())
            if u.path == "/api/profiles":
                return self._json({
                    "default": qrcast.DEFAULT_PROFILE,
                    "profiles": [qrcast.plan(p, 0) for p in qrcast.PROFILES.values()],
                })
            if u.path == "/api/download":
                s = self._session(q)
                if not (s.rx and s.rx.ready and s.data):
                    return self._err(409, "not finished")
                name = Path(s.rx.manifest.name or "received.bin").name
                return self._send(200, s.data, "application/octet-stream", {
                    "Content-Disposition": f'attachment; filename="{name}"'})
            return self._static(u.path)
        except KeyError as e:
            self._err(404, str(e))
        except Exception as e:                                  # pragma: no cover
            self._err(500, f"{type(e).__name__}: {e}")

    def _static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (WEB / rel).resolve()
        if not str(target).startswith(str(WEB.resolve())) or not target.is_file():
            return self._err(404, "not found")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self._send(200, target.read_bytes(), ctype)

    # -- POST --------------------------------------------------------------------
    def do_POST(self) -> None:
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/api/send":
                return self._start_send(q)
            if u.path == "/api/recv":
                s = Session(rx=qrcast.ReceiverSession(grid_hint=int((q.get("grid") or [1])[0])))
                SESSIONS[s.id] = s
                return self._json(s.stats())
            if u.path == "/api/feed":
                return self._feed(q)
            if u.path == "/api/reset":
                s = self._session(q)
                SESSIONS.pop(s.id, None)
                return self._json({"ok": True})
            self._err(404, "not found")
        except KeyError as e:
            self._err(404, str(e))
        except ValueError as e:
            self._err(400, str(e))
        except Exception as e:                                  # pragma: no cover
            self._err(500, f"{type(e).__name__}: {e}")

    def _start_send(self, q) -> None:
        """Body = the raw file bytes. Query: name, profile, screen."""
        data = self._body()
        if not data:
            return self._err(400, "empty upload")
        name = (q.get("name") or ["file.bin"])[0]
        pname = (q.get("profile") or [qrcast.DEFAULT_PROFILE])[0]
        if pname not in qrcast.PROFILES:
            return self._err(400, f"unknown profile {pname}")
        screen = int((q.get("screen") or [1200])[0])
        tx = qrcast.SenderSession.from_bytes(data, Path(name).name, qrcast.PROFILES[pname],
                                             screen_px=screen)
        s = Session(tx=tx, name=tx.manifest.name)
        SESSIONS[s.id] = s
        return self._json(s.stats())

    def _feed(self, q) -> None:
        """Body = raw grayscale pixels, one byte per pixel. Query: w, h, grid."""
        w = int((q.get("w") or [0])[0])
        h = int((q.get("h") or [0])[0])
        grid = int((q.get("grid") or [1])[0])
        s = self._session(q)
        raw = self._body()
        if w * h != len(raw):
            return self._err(400, f"expected {w*h} bytes, got {len(raw)}")
        gray = np.frombuffer(raw, np.uint8).reshape(h, w)
        return self._json(s.feed(gray, grid))


def make_server(host: str = "127.0.0.1", port: int = 8770) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    return srv


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="qrcast web UI + API")
    ap.add_argument("--host", default=os.environ.get("QRCAST_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("QRCAST_PORT", 8770)))
    a = ap.parse_args()

    DATA.mkdir(parents=True, exist_ok=True)
    srv = make_server(a.host, a.port)
    print(f"qrcast web UI   http://{a.host if a.host != '0.0.0.0' else 'localhost'}:{a.port}")
    print(f"received files  {DATA.resolve()}")
    print("camera note     browsers only allow camera access on http://localhost (or HTTPS)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
