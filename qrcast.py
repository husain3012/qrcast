"""
qrcast core — optical file transfer over screen -> camera, with no network and no cable.

This module is the ONLY place the protocol lives. The CLI tools (sender.py, receiver.py)
and the web backend (server.py) all import it, so there is exactly one codec, one wire
format and one set of bugs.

    pip install numpy zxing-cpp            # required
    pip install pillow                     # only for reading/writing image files
    pip install opencv-python              # only for receiver.py --camera

=============================================================================
Design, and why
=============================================================================
* ONE-WAY, RATELESS. The sender loops forever emitting *fountain-coded* symbols
  (LT code). The receiver keeps whatever decodes and stops as soon as it can rebuild
  the file. There is no ACK, no NACK, no back channel and no retransmission logic:
  a blurred, torn or missed symbol is simply never missed. This is what makes it
  fast -- an ACK per frame would cost a 300-600 ms camera round trip and cap the
  link at 2-3 frames/s.

* LT FOUNTAIN, MEASURED. Every symbol is a random XOR of source blocks (degrees from a
  robust-soliton distribution). The receiver needs ~1.02x k symbols to rebuild a 100 MB
  file, whatever it drops along the way -- measured, not hoped. A systematic "send every
  block once, then repair" scheme was tried first and is *worse*: finishing the last few
  blocks turns into coupon-collecting (1.53x overhead at 5% loss vs 1.13x for the
  fountain), because the sender has no idea which blocks the camera actually missed.

* TILED FRAMES. Each displayed frame carries grid x grid independent QR symbols, each
  with its own CRC. The frame payload therefore scales with screen area instead of
  being capped at QR's hard 2,953-byte-per-symbol ceiling, and a torn frame still
  delivers the tiles that survived. (Measured: 2x2 of v40 beats a single v40 by ~3.5x.)

* THE BINDING CONSTRAINT IS PIXELS PER QR MODULE. Below ~3 camera pixels per module
  nothing decodes; above ~4 it is basically free. Every profile below is just a way of
  spending that budget. `qrcast.PROFILES` trades symbol density for robustness.

* Integrity: CRC32 per symbol (cheap, rejects torn/garbled tiles) + SHA-256 over the
  whole file (authoritative).
"""
from __future__ import annotations

import hashlib
import math
import struct
import zlib
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterator, Sequence

import numpy as np
import zxingcpp

__all__ = [
    # profiles / planning
    "PROFILES", "Profile", "DEFAULT_PROFILE", "plan", "human",
    # the two things an application actually needs
    "SenderSession", "ReceiverSession",
    # the pieces, for anyone building something else on top
    "Manifest", "Encoder", "Decoder", "symbol_blocks",
    "encode_symbol", "decode_frame", "render_frame", "pack_frame_for_browser",
    "usable_capacity", "qr_side", "simulate_capture", "HDR", "MAGIC",
]

# ======================================================================== wire format
MAGIC = b"QC"
PROTO = 1
KIND_DATA = 0
KIND_MANIFEST = 1
#      magic  proto kind  stream  k     blk   sym_id crc32
HDR = struct.Struct(">2s B B H I H I I")   # 20 bytes, big-endian
assert HDR.size == 20


def pack_symbol(kind: int, stream: int, k: int, blk: int, sym_id: int, payload: bytes,
                pad_to: int) -> bytes:
    """One QR symbol's bytes. Padded to a fixed length so every symbol encodes to the
    same QR version -- if symbols changed size, the tile layout would change too."""
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    out = HDR.pack(MAGIC, PROTO, kind, stream, k, blk, sym_id, crc) + payload
    if len(out) > pad_to:
        raise ValueError(f"symbol too big: {len(out)} > {pad_to}")
    return out + b"\0" * (pad_to - len(out))


def unpack_symbol(raw: bytes) -> tuple[int, int, int, int, int, bytes] | None:
    """-> (kind, stream, k, blk, sym_id, payload) or None if it is not ours / corrupt."""
    if len(raw) < HDR.size:
        return None
    magic, proto, kind, stream, k, blk, sym_id, crc = HDR.unpack(raw[: HDR.size])
    if magic != MAGIC or proto != PROTO:
        return None
    payload = raw[HDR.size : HDR.size + blk]
    if len(payload) < blk or (zlib.crc32(payload) & 0xFFFFFFFF) != crc:
        return None
    return kind, stream, k, blk, sym_id, payload


# ------------------------------------------------------------------------- manifest
@dataclass
class Manifest:
    """File metadata. Travels in its own symbol kind, repeated every `manifest_every`
    symbols so the receiver picks it up in the first second or two."""
    name: str
    size: int          # bytes of the ORIGINAL file
    sha256: bytes      # 32 bytes
    flags: int = 0     # bit0: payload is zlib-compressed

    ZLIB = 1
    _S = struct.Struct(">QB32sH")

    def pack(self) -> bytes:
        nb = self.name.encode()[:512]
        return self._S.pack(self.size, self.flags, self.sha256, len(nb)) + nb

    @classmethod
    def unpack(cls, b: bytes) -> "Manifest":
        size, flags, sha, nlen = cls._S.unpack(b[: cls._S.size])
        name = b[cls._S.size : cls._S.size + nlen].decode(errors="replace")
        return cls(name=name, size=size, sha256=sha, flags=flags)


# ========================================================================== profiles
@dataclass(frozen=True)
class Profile:
    """A point on the density<->robustness curve."""
    name: str
    version: int   # QR version per symbol (1-40); 40 = 177x177 modules = the max
    ecc: str       # L/M/Q/H -- L maximises payload; the fountain handles losses
    grid: int      # grid x grid symbols per displayed frame
    fps: int       # displayed frames per second
    note: str


# The camera needs >= ~3-4 pixels per QR module, and a 1080p webcam that is filled by the
# sender's screen gives you roughly 900-1080 usable pixels across. That budget -- not the
# QR spec -- is what sizes these profiles:
#
#   profile   symbols        modules   integer scale on 1080p   px/module   bytes/frame
#   turbo     2x2 of v27     266       x4 -> 1064 px (98%)      ~4.0        5,772   <- 2x fast
#   fast      1   of v40     185       x5 ->  925 px (86%)      ~5.0        2,931
#   balanced  1   of v28     137       x7 ->  959 px (89%)      ~7.0        1,506
#   safe      1   of v18     109       x9 ->  981 px (91%)      ~9.0          538   (ECC M)
#
# Those px/module numbers are the whole ballgame: measured against the simulated camera,
# tiles decode 100% at 3.7 px/module and 0% at 3.4. The cliff is that sharp.
#
# Note the "integer scale" column -- it is not a detail. A QR module must be a whole number
# of screen pixels (a fractional scale resamples the edges and throws away contrast), so the
# grid is drawn at the largest integer scale that fits and the leftover screen is wasted.
# Wasted screen is wasted camera: at 81% utilisation, 290 modules across a 1080p frame give
# only 3.0 px/module and nothing decodes. Each profile is therefore chosen so its module
# grid lands *just under* a common screen height at an integer scale.
#
# A single QR symbol can never hold more than 2,953 bytes, so `turbo` tiling is the only
# way past that ceiling. Going further (3x3, or 2x2 of v40) needs more than 1080p.
PROFILES: dict[str, Profile] = {
    "turbo":    Profile("turbo",    27, "L", 2, 12, "2x2 tiles - fastest, wants the screen to fill a 1080p camera"),
    "fast":     Profile("fast",     40, "L", 1, 12, "one dense code - the sweet spot for an average laptop webcam"),
    "balanced": Profile("balanced", 28, "L", 1, 10, "forgiving of blur, distance, glare and shaky hands"),
    "safe":     Profile("safe",     18, "M", 1, 8,  "phone cameras, bad light, long range - slow but stubborn"),
}
DEFAULT_PROFILE = "fast"


# ===================================================================== QR encode/decode
_EC_LEVELS = ("L", "M", "Q", "H")


def qr_side(version: int, quiet: int = 4) -> int:
    """Symbol width in modules, including the quiet zone."""
    return 17 + 4 * version + 2 * quiet


def encode_symbol(payload: bytes, ecc: str = "L") -> np.ndarray:
    """bytes -> (n, n) uint8 module bitmap (0 = dark, 255 = light), quiet zone included."""
    bc = zxingcpp.create_barcode(payload, zxingcpp.BarcodeFormat.QRCode, ec_level=ecc)
    return np.asarray(zxingcpp.write_barcode_to_image(bc), dtype=np.uint8)


@lru_cache(maxsize=64)
def usable_capacity(version: int, ecc: str) -> int:
    """Largest byte-mode payload that still fits `version` at `ecc`, MEASURED against the
    encoder rather than taken from the textbook table.

    The table is wrong for us: the encoder emits an ECI header for binary data, which
    eats a couple of bytes (v40-L holds 2951, not 2953). Getting this wrong by one byte
    would silently bump every symbol to the next QR version and break the tile layout, so
    we bisect for it at startup (~0.15 s, cached) and the result travels in the header --
    which means the receiver never needs a table at all.
    """
    if ecc not in _EC_LEVELS or not 1 <= version <= 40:
        raise ValueError(f"bad QR profile: v{version}-{ecc}")
    want = qr_side(version)
    lo, hi, best = 1, 3000, 0
    while lo <= hi:
        mid = (lo + hi) // 2
        try:
            side = encode_symbol(b"x" * mid, ecc).shape[0]
        except Exception:
            hi = mid - 1
            continue
        if side <= want:
            best, lo = mid, mid + 1
        else:
            hi = mid - 1
    if best <= HDR.size:
        raise ValueError(f"v{version}-{ecc} is too small to carry a {HDR.size}-byte header")
    return best


def render_frame(symbols: Sequence[np.ndarray], screen_px: int, grid: int) -> np.ndarray:
    """Lay out up to grid*grid module bitmaps on one square white 'screen'.

    Module scaling is always an INTEGER number of pixels: a fractional scale resamples
    the module edges and throws away contrast before the camera even sees the screen.
    """
    screen = np.full((screen_px, screen_px), 255, np.uint8)
    cell = screen_px // grid
    for i, m in enumerate(symbols[: grid * grid]):
        scale = max(1, cell // m.shape[0])
        tile = np.kron(m, np.ones((scale, scale), np.uint8))
        r, c = divmod(i, grid)
        pad = (cell - tile.shape[0]) // 2
        y, x = r * cell + pad, c * cell + pad
        screen[y : y + tile.shape[0], x : x + tile.shape[1]] = tile
    return screen


def decode_frame(img: np.ndarray, grid: int = 1) -> list[bytes]:
    """Every QR payload in one captured camera frame (grayscale uint8).

    Pass 1 is a geometry-free multi-symbol detect over the whole frame. Whatever it
    misses is retried on per-cell crops, using the grid both sides already agreed on --
    cheaper and more reliable than making the detector hunt for 4 symbols in a 1080p
    frame.
    """
    out: dict[bytes, None] = {}
    for r in zxingcpp.read_barcodes(img, formats=zxingcpp.BarcodeFormat.QRCode):
        if r.valid and r.bytes:
            out[bytes(r.bytes)] = None
    if grid > 1 and len(out) < grid * grid:
        h, w = img.shape[:2]
        ch, cw = h // grid, w // grid
        m = int(0.06 * ch)
        for ri in range(grid):
            for ci in range(grid):
                cell = np.ascontiguousarray(
                    img[max(0, ri * ch - m) : min(h, (ri + 1) * ch + m),
                        max(0, ci * cw - m) : min(w, (ci + 1) * cw + m)]
                )
                for r in zxingcpp.read_barcodes(cell, formats=zxingcpp.BarcodeFormat.QRCode):
                    if r.valid and r.bytes:
                        out[bytes(r.bytes)] = None
    return list(out)


def pack_frame_for_browser(symbols: Sequence[np.ndarray]) -> bytes:
    """Serialise a frame's module bitmaps for the web UI.

    The browser gets the *module matrices* (1 bit per module, ~4 KB for a v40 symbol),
    not pixels and not a JS-side QR encoder. So there is exactly one QR encoder in the
    project (this one), the browser just blits bits to a canvas, and the wire stays tiny.

    Layout: u8 count, u16 side, then ceil(side*side/8) packed bits per symbol (1 = dark).
    """
    if not symbols:
        return b"\0\0\0"
    side = symbols[0].shape[0]
    buf = bytearray(struct.pack(">BH", len(symbols), side))
    for m in symbols:
        buf += np.packbits((m == 0).astype(np.uint8).ravel()).tobytes()
    return bytes(buf)


# ======================================================================= fountain code
_M64 = (1 << 64) - 1


class _Rng:
    """SplitMix64. A hand-rolled PRNG on purpose: the sender and receiver must derive the
    *identical* block list from a symbol id, on any OS, forever. Anything from a library
    is a compatibility bet."""

    __slots__ = ("s",)

    def __init__(self, seed: int) -> None:
        self.s = seed & _M64

    def next(self) -> int:
        self.s = (self.s + 0x9E3779B97F4A7C15) & _M64
        z = self.s
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _M64
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _M64
        return (z ^ (z >> 31)) & _M64

    def uniform(self) -> float:
        return (self.next() >> 11) / float(1 << 53)


@lru_cache(maxsize=8)
def _soliton_cdf(k: int, c: float = 0.01, delta: float = 0.5) -> np.ndarray:
    """Robust soliton distribution over degrees 1..k (Luby).

    c and delta were swept against the real decoder at k=35,776 (a 100 MB file): c=0.01
    needs 1.02x k symbols, c=0.1 needs 1.06x. Mean degree lands around 20, i.e. ~59 KB of
    XOR per symbol -- nothing next to the 11 ms the QR encoder costs.
    """
    if k <= 1:
        return np.array([1.0])
    r = max(1.0, c * math.log(k / delta) * math.sqrt(k))
    spike = min(k, max(2, int(round(k / r))))
    p = np.zeros(k + 1)
    p[1] = 1.0 / k                                   # ideal soliton
    d = np.arange(2, k + 1)
    p[2:] = 1.0 / (d * (d - 1))
    p[1 : spike] += r / (k * np.arange(1, spike))    # robust tail
    p[spike] += r * math.log(r / delta) / k          # the spike that finishes the job
    p /= p.sum()
    return np.cumsum(p)


def symbol_blocks(sym_id: int, k: int, stream: int = 0) -> list[int]:
    """Which source blocks this symbol XORs together.

    Deterministic from the symbol id alone -- which is why the header never has to carry
    the block list, and why the sender and receiver must agree on the PRNG bit for bit.
    """
    if k <= 2:
        return [sym_id % k]                          # degenerate: just cycle
    rng = _Rng((stream << 40) ^ (sym_id * 0x2545F4914F6CDD1D))
    cdf = _soliton_cdf(k)
    d = int(np.searchsorted(cdf, rng.uniform()))
    d = min(max(d, 1), k)
    if d >= k:
        return list(range(k))
    picked: set[int] = set()
    while len(picked) < d:
        picked.add(rng.next() % k)
    return sorted(picked)


class Encoder:
    """Source blocks -> an endless stream of symbols."""

    def __init__(self, payload: np.ndarray, stream: int) -> None:
        self.blocks = payload                        # (k, blk) uint8, zero-padded
        self.k, self.blk = payload.shape
        self.stream = stream

    def symbol(self, sym_id: int) -> bytes:
        idx = symbol_blocks(sym_id, self.k, self.stream)
        if len(idx) == 1:
            data = self.blocks[idx[0]]
        else:
            data = np.bitwise_xor.reduce(self.blocks[idx], axis=0)
        return data.tobytes()


class Decoder:
    """Peeling (belief-propagation) LT decoder.

    Feed it symbols in any order, with any gaps. It XORs out the blocks it already knows,
    solves anything that reduces to a single unknown, and ripples that through the symbols
    it had parked. Duplicate symbol ids are dropped before any work is done -- the sender
    holds each frame for 2-3 camera frames, so duplicates are the norm, not the exception.
    """

    def __init__(self, k: int, blk: int, stream: int = 0,
                 blocks: np.ndarray | None = None, have: np.ndarray | None = None) -> None:
        self.k, self.blk, self.stream = k, blk, stream
        self.blocks = blocks if blocks is not None else np.zeros((k, blk), np.uint8)
        self.have = have if have is not None else np.zeros(k, bool)
        self.n_have = int(self.have.sum())
        self._pending: dict[int, tuple[np.ndarray, set[int]]] = {}
        self._waiting: dict[int, set[int]] = {}      # block -> symbol ids needing it
        self._seen: set[int] = set()                 # symbol ids already ingested
        self.symbols_seen = 0                        # including duplicates
        self.symbols_new = 0                         # distinct -- this is what progress uses
        self.duplicates = 0

    # -- public ------------------------------------------------------------------
    @property
    def done(self) -> bool:
        return self.n_have >= self.k

    @property
    def progress(self) -> float:
        """How close we are, as a LINEAR number the UI can show.

        Decoded-blocks is the wrong metric for a fountain: peeling sits near zero and then
        avalanches in the last 2% of symbols. Distinct symbols collected over k is honest,
        monotonic, and hits ~1.0 exactly when the file pops out.
        """
        if self.done:
            return 1.0
        if not self.k:
            return 0.0
        return min(0.999, (self.symbols_new + self.n_have * 0.0) / self.k)

    def add(self, sym_id: int, data: bytes) -> int:
        """Feed one symbol. Returns how many new source blocks that unlocked."""
        self.symbols_seen += 1
        if self.done:
            return 0
        # The sender holds each frame for several camera frames, so 2-3 captures of the
        # same symbol is the norm. Drop them before doing any numpy work.
        if sym_id in self._seen:
            self.duplicates += 1
            return 0
        self._seen.add(sym_id)
        self.symbols_new += 1
        vec = np.frombuffer(data, np.uint8)
        if vec.size != self.blk:
            return 0
        idx = symbol_blocks(sym_id, self.k, self.stream)
        unknown = [i for i in idx if not self.have[i]]
        if not unknown:
            return 0                                  # nothing new in it
        if len(unknown) < len(idx):                   # strip the blocks we already know
            vec = vec.copy()
            known = [i for i in idx if self.have[i]]
            if known:
                vec ^= np.bitwise_xor.reduce(self.blocks[known], axis=0)
        before = self.n_have
        self._ingest(sym_id, vec, set(unknown))
        return self.n_have - before

    def state(self) -> tuple[np.ndarray, np.ndarray]:
        return self.blocks, self.have

    # -- internals ---------------------------------------------------------------
    def _ingest(self, sym_id: int, vec: np.ndarray, unknown: set[int]) -> None:
        stack: list[tuple[np.ndarray, int]] = []
        if len(unknown) == 1:
            stack.append((vec, next(iter(unknown))))
        else:
            self._pending[sym_id] = (vec.copy(), unknown)
            for b in unknown:
                self._waiting.setdefault(b, set()).add(sym_id)

        while stack:
            data, blk_i = stack.pop()
            if self.have[blk_i]:
                continue
            self.blocks[blk_i] = data
            self.have[blk_i] = True
            self.n_have += 1
            # Ripple: every pending symbol that was waiting on this block gets simpler.
            for sid in self._waiting.pop(blk_i, ()):
                entry = self._pending.get(sid)
                if entry is None:
                    continue
                pvec, punknown = entry
                if blk_i not in punknown:
                    continue
                pvec ^= data
                punknown.discard(blk_i)
                if len(punknown) == 1:
                    last = next(iter(punknown))
                    del self._pending[sid]
                    self._waiting.get(last, set()).discard(sid)
                    stack.append((pvec, last))
                elif not punknown:
                    del self._pending[sid]


# ======================================================================== sessions
def _pad_to_blocks(data: bytes, blk: int) -> np.ndarray:
    k = max(1, -(-len(data) // blk))
    buf = np.zeros(k * blk, np.uint8)
    buf[: len(data)] = np.frombuffer(data, np.uint8)
    return buf.reshape(k, blk)


@dataclass
class SenderSession:
    """Everything the display loop needs. Frames are produced on demand, forever."""
    manifest: Manifest
    encoder: Encoder
    profile: Profile
    capacity: int
    screen_px: int = 1200
    manifest_every: int = 60          # ~1.7% of symbols; arrives in the first second
    _next_id: int = 0
    _emitted: int = 0

    # -- construction ------------------------------------------------------------
    @classmethod
    def from_bytes(cls, data: bytes, name: str, profile: Profile,
                   screen_px: int = 1200, compress: str = "auto",
                   stream: int | None = None) -> "SenderSession":
        sha = hashlib.sha256(data).digest()
        flags = 0
        body = data
        if compress == "on" or (compress == "auto" and _worth_compressing(data)):
            packed = zlib.compress(data, 6)
            if len(packed) < len(data):
                body, flags = packed, Manifest.ZLIB
        cap = usable_capacity(profile.version, profile.ecc)
        blk = cap - HDR.size
        blocks = _pad_to_blocks(body, blk)
        # The stream id keys the fountain's PRNG, and it is derived from the file rather
        # than randomly: restart the sender and it emits the *same* stream, so a receiver
        # that saved half a transfer can carry on instead of starting over.
        stream = stream if stream is not None else int.from_bytes(sha[:2], "big")
        return cls(
            manifest=Manifest(name=name, size=len(data), sha256=sha, flags=flags),
            encoder=Encoder(blocks, stream),
            profile=profile,
            capacity=cap,
            screen_px=screen_px,
        )

    # -- stats -------------------------------------------------------------------
    @property
    def k(self) -> int:
        return self.encoder.k

    @property
    def blk(self) -> int:
        return self.encoder.blk

    @property
    def symbols_per_frame(self) -> int:
        return self.profile.grid ** 2

    @property
    def bytes_per_frame(self) -> int:
        return self.blk * self.symbols_per_frame

    @property
    def frames_for_one_pass(self) -> int:
        return -(-self.k // self.symbols_per_frame)

    # -- the stream --------------------------------------------------------------
    def next_symbol_bytes(self) -> bytes:
        """One QR symbol's payload: mostly data, with a manifest sprinkled in."""
        if self._emitted % self.manifest_every == 0:
            raw = pack_symbol(KIND_MANIFEST, self.encoder.stream, self.k, self.blk,
                              self._emitted, self.manifest.pack().ljust(self.blk, b"\0"),
                              self.capacity)
        else:
            sid = self._next_id
            self._next_id += 1
            raw = pack_symbol(KIND_DATA, self.encoder.stream, self.k, self.blk, sid,
                              self.encoder.symbol(sid), self.capacity)
        self._emitted += 1
        return raw

    def next_frame_symbols(self) -> list[np.ndarray]:
        return [encode_symbol(self.next_symbol_bytes(), self.profile.ecc)
                for _ in range(self.symbols_per_frame)]

    def next_frame_image(self) -> np.ndarray:
        return render_frame(self.next_frame_symbols(), self.screen_px, self.profile.grid)

    def frames(self, limit: int | None = None) -> Iterator[np.ndarray]:
        n = 0
        while limit is None or n < limit:
            yield self.next_frame_image()
            n += 1

    @property
    def symbols_emitted(self) -> int:
        return self._emitted

    @property
    def pass_progress(self) -> float:
        """How far through the first (systematic) pass we are -- the honest ETA."""
        return min(1.0, self._next_id / self.k) if self.k else 1.0


def _worth_compressing(data: bytes, probe: int = 1 << 20) -> bool:
    sample = data[:probe]
    if not sample:
        return False
    return len(zlib.compress(sample, 1)) < 0.95 * len(sample)


@dataclass
class ReceiverSession:
    """Feed it camera frames (or decoded symbols); it tells you when the file is whole."""
    decoder: Decoder | None = None
    manifest: Manifest | None = None
    stream: int | None = None
    frames_seen: int = 0
    frames_with_data: int = 0
    symbols_decoded: int = 0
    symbols_rejected: int = 0
    grid_hint: int = 1
    on_progress: object = None   # optional callable(session)            -> UI updates
    on_symbol: object = None     # optional callable(session, id, bytes) -> resume log

    # -- input -------------------------------------------------------------------
    def feed_frame(self, img: np.ndarray) -> int:
        """One captured camera frame (grayscale uint8). Returns new blocks recovered."""
        self.frames_seen += 1
        gained = 0
        found = decode_frame(img, self.grid_hint)
        # Work out the sender's layout instead of making the user tell us: a frame that
        # yields several symbols is tiled, and knowing that lets decode_frame() use its
        # per-cell fallback for the tiles the whole-frame pass misses.
        if len(found) >= 5:
            self.grid_hint = max(self.grid_hint, 3)
        elif len(found) >= 2:
            self.grid_hint = max(self.grid_hint, 2)
        for raw in found:
            gained += self.feed_symbol(raw)
        if found:
            self.frames_with_data += 1
        return gained

    def feed_symbol(self, raw: bytes) -> int:
        parsed = unpack_symbol(raw)
        if parsed is None:
            self.symbols_rejected += 1
            return 0
        kind, stream, k, blk, sym_id, payload = parsed
        if self.stream is None:
            self.stream = stream
        elif stream != self.stream:
            self.symbols_rejected += 1      # a different sender is in frame
            return 0
        self.symbols_decoded += 1

        if kind == KIND_MANIFEST:
            if self.manifest is None:
                self.manifest = Manifest.unpack(payload)
            return 0

        if self.decoder is None:
            self.decoder = Decoder(k, blk, stream)
        was_new = sym_id not in self.decoder._seen
        gained = self.decoder.add(sym_id, payload)
        if was_new and callable(self.on_symbol):
            self.on_symbol(self, sym_id, payload)          # resume log
        if gained and callable(self.on_progress):
            self.on_progress(self)
        return gained

    # -- output ------------------------------------------------------------------
    @property
    def ready(self) -> bool:
        return self.decoder is not None and self.decoder.done and self.manifest is not None

    @property
    def progress(self) -> float:
        return self.decoder.progress if self.decoder else 0.0

    @property
    def blocks_total(self) -> int:
        return self.decoder.k if self.decoder else 0

    @property
    def blocks_have(self) -> int:
        return self.decoder.n_have if self.decoder else 0

    def file_bytes(self) -> bytes:
        """The rebuilt file. Raises if the SHA-256 does not match."""
        if not self.ready:
            raise RuntimeError("transfer is not complete")
        body = self.decoder.blocks.reshape(-1).tobytes()
        if self.manifest.flags & Manifest.ZLIB:
            data = zlib.decompress(body)
        else:
            data = body
        data = data[: self.manifest.size]
        if hashlib.sha256(data).digest() != self.manifest.sha256:
            raise ValueError("SHA-256 mismatch: the file is corrupt (this should not happen)")
        return data

    def stats(self) -> dict:
        d = {
            "progress": round(self.progress, 4),
            "blocks_have": self.blocks_have,
            "blocks_total": self.blocks_total,
            "frames_seen": self.frames_seen,
            "frames_with_data": self.frames_with_data,
            "symbols_decoded": self.symbols_decoded,
            "symbols_rejected": self.symbols_rejected,
            "ready": self.ready,
        }
        if self.decoder:
            d["symbols_new"] = self.decoder.symbols_new
            d["duplicates"] = self.decoder.duplicates
            d["overhead"] = round(self.decoder.symbols_new / max(1, self.decoder.k), 3)
        if self.manifest:
            d["name"] = self.manifest.name
            d["size"] = self.manifest.size
        return d


# ==================================================================== test channel
def simulate_capture(screen: np.ndarray, *, scale: float = 0.5, blur: float = 1.2,
                     noise: float = 8.0, rotate: float = 1.5,
                     rng: np.random.Generator | None = None) -> np.ndarray:
    """Pretend to be the other laptop's webcam: the screen fills only part of the frame
    (that is what sets pixels-per-module), the lens is soft, the sensor is noisy and the
    laptops are never quite square to each other. Used by --selftest."""
    from PIL import Image, ImageFilter   # optional dependency, test path only

    rng = rng or np.random.default_rng()
    img = Image.fromarray(screen)
    if rotate:
        img = img.rotate(rotate, resample=Image.BILINEAR, fillcolor=255)
    w = max(16, int(img.width * scale))
    img = img.resize((w, w), Image.BILINEAR)
    if blur:
        img = img.filter(ImageFilter.GaussianBlur(blur))
    a = np.asarray(img, dtype=np.float32)
    if noise:
        a += rng.normal(0.0, noise, a.shape)
    return np.clip(a, 0, 255).astype(np.uint8)


# ========================================================================= helpers
def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.1f} GB"


def eta_seconds(session: SenderSession, fps: float) -> float:
    """How long one full systematic pass takes -- i.e. the best case for the receiver."""
    return session.frames_for_one_pass / max(fps, 0.1)


def plan(profile: Profile, size: int, screen_px: int = 1200) -> dict:
    """What this profile means in practice, before you commit to it."""
    cap = usable_capacity(profile.version, profile.ecc)
    blk = cap - HDR.size
    per_frame = blk * profile.grid ** 2
    side = qr_side(profile.version) * profile.grid
    return {
        "profile": profile.name,
        "qr": f"v{profile.version}-{profile.ecc} x {profile.grid}x{profile.grid}",
        "bytes_per_symbol": blk,
        "bytes_per_frame": per_frame,
        "fps": profile.fps,
        "throughput_KBps": round(per_frame * profile.fps / 1024, 1),
        "blocks": -(-size // blk) if size else 0,
        "one_pass_seconds": round(-(-size // per_frame) / profile.fps, 1) if size else 0,
        "modules_across": side,
        "min_camera_px_across": side * 3,   # the >=3 px/module rule, as a camera requirement
        "note": profile.note,
    }
