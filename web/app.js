/* qrcast web UI — plain JavaScript, no framework, no build step, no QR library.
 *
 * The browser is deliberately dumb:
 *   SEND    pull a frame from /api/frame (packed QR module bits) -> blit to a canvas.
 *   RECEIVE grab a camera frame -> POST the raw grayscale bytes to /api/feed -> show progress.
 *
 * Every line of protocol (fountain coding, QR, CRC, SHA-256) lives once, in qrcast.py, and is
 * shared with the CLI. The only thing implemented twice is "draw a bitmap", which is fine.
 *
 * Two details that matter for speed:
 *   * ImageData is written straight from the packed bits — no per-module fillRect, no string
 *     parsing, no allocation per frame.
 *   * The capture loop is strictly one-in-flight: the next frame is only sent after the
 *     previous POST returns. That is natural back-pressure — if Python falls behind, we drop
 *     camera frames instead of queueing them, and dropped frames cost a fountain nothing.
 */
"use strict";

const $ = (id) => document.getElementById(id);
const fmt = (b) => {
  const u = ["B", "KB", "MB", "GB"];
  let i = 0;
  while (b >= 1024 && i < 3) { b /= 1024; i++; }
  return `${i ? b.toFixed(1) : b | 0} ${u[i]}`;
};

/* ------------------------------------------------------------------ tabs */
for (const b of document.querySelectorAll("#tabs button")) {
  b.onclick = () => {
    document.querySelectorAll("#tabs button").forEach((x) => x.classList.toggle("on", x === b));
    $("send").hidden = b.dataset.tab !== "send";
    $("recv").hidden = b.dataset.tab !== "recv";
  };
}

/* ================================================================== SEND */
const sendState = { id: null, timer: null, drawn: 0, t0: 0, profiles: [] };

fetch("/api/profiles").then((r) => r.json()).then((d) => {
  sendState.profiles = d.profiles;
  $("profile").innerHTML = d.profiles
    .map((p) => `<option value="${p.profile}" ${p.profile === d.default ? "selected" : ""}>
                   ${p.profile} — ${p.qr}, ${p.throughput_KBps} KB/s</option>`)
    .join("");
  showPlan();
});
$("profile").onchange = showPlan;
$("file").onchange = showPlan;

function showPlan() {
  const p = sendState.profiles.find((x) => x.profile === $("profile").value);
  const f = $("file").files[0];
  if (!p) return;
  const parts = [`${p.qr} at ${p.fps} fps → ~${p.throughput_KBps} KB/s`,
                 `needs ≥ ${p.min_camera_px_across} camera px across the screen`];
  if (f) {
    const frames = Math.ceil(f.size / p.bytes_per_frame);
    parts.unshift(`${fmt(f.size)} → ${frames} frames ≈ ${(frames / p.fps / 60).toFixed(1)} min per pass`);
  }
  $("plan").textContent = parts.join("  ·  ");
  $("tip").textContent = p.note;
}

$("start").onclick = async () => {
  const f = $("file").files[0];
  if (!f) return alert("pick a file first");
  $("start").disabled = true;
  $("start").textContent = "uploading…";
  const q = new URLSearchParams({ name: f.name, profile: $("profile").value, screen: 1200 });
  const r = await fetch("/api/send?" + q, { method: "POST", body: f });   // raw body, no multipart
  if (!r.ok) {
    $("start").disabled = false;
    $("start").textContent = "Start sending";
    return alert("upload failed: " + (await r.text()));
  }
  const s = await r.json();
  sendState.id = s.id;
  sendState.t0 = performance.now();
  sendState.drawn = 0;
  $("fs").disabled = $("stop").disabled = false;
  $("start").textContent = "sending…";
  playFrames(s);
};

$("stop").onclick = () => {
  clearTimeout(sendState.timer);
  sendState.id = null;
  $("start").disabled = false;
  $("start").textContent = "Start sending";
  $("fs").disabled = $("stop").disabled = true;
};

$("fs").onclick = () => $("stage").requestFullscreen?.();

/* Unpack a frame blob and draw it. Format (see qrcast.pack_frame_for_browser):
     u8 count | u16 side | count * ceil(side*side/8) packed bits, 1 = dark module      */
function drawFrame(buf, canvas) {
  const v = new DataView(buf);
  const count = v.getUint8(0);
  const side = v.getUint16(1);
  if (!count || !side) return;
  const bitsPerSym = Math.ceil((side * side) / 8);
  const grid = Math.ceil(Math.sqrt(count));

  // Size the canvas so one QR module is an INTEGER number of pixels, and so the canvas is
  // displayed 1:1 (no CSS stretching). A fractional scale resamples the module edges and
  // throws away contrast before the camera has even seen the screen -- the single easiest
  // way to make this whole thing stop working.
  const stage = canvas.parentElement;
  const fs = document.fullscreenElement === stage;
  const box = stage.getBoundingClientRect();
  // In fullscreen, spend every pixel: one scale step (4 -> 3) costs 25% of the throughput.
  const availW = fs ? window.innerWidth : (box.width || 600);
  const availH = fs ? window.innerHeight : (window.innerHeight || 800) * 0.78;
  const avail = Math.max(200, Math.min(availW, availH) - 2);
  const scale = Math.max(1, Math.floor(avail / (grid * side)));
  const px = side * scale;
  const full = grid * px;
  if (canvas.width !== full) {
    canvas.width = canvas.height = full;
    canvas.style.width = canvas.style.height = full + "px";
  }

  const ctx = canvas.getContext("2d", { alpha: false });
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, full, full);

  const img = ctx.createImageData(px, px);
  const data = img.data;
  for (let s = 0; s < count; s++) {
    const base = 3 + s * bitsPerSym;
    for (let my = 0; my < side; my++) {
      for (let mx = 0; mx < side; mx++) {
        const bit = my * side + mx;
        const dark = (v.getUint8(base + (bit >> 3)) >> (7 - (bit & 7))) & 1;
        const val = dark ? 0 : 255;
        // expand one module into scale*scale pixels
        for (let dy = 0; dy < scale; dy++) {
          let o = (((my * scale + dy) * px) + mx * scale) * 4;
          for (let dx = 0; dx < scale; dx++) {
            data[o] = data[o + 1] = data[o + 2] = val;
            data[o + 3] = 255;
            o += 4;
          }
        }
      }
    }
    const r = Math.floor(s / grid), c = s % grid;
    ctx.putImageData(img, c * px, r * px);
  }
}

async function playFrames(meta) {
  const canvas = $("screen");
  const period = 1000 / (meta.target_fps || 10);
  const tick = async () => {
    if (!sendState.id) return;
    const started = performance.now();
    try {
      const r = await fetch(`/api/frame?s=${sendState.id}`);
      if (!r.ok) throw new Error(await r.text());
      drawFrame(await r.arrayBuffer(), canvas);
      sendState.drawn++;
    } catch (e) {
      $("sendStats").textContent = "sender stopped: " + e.message;
      return;
    }
    if (sendState.drawn % 5 === 0) updateSendStats(meta);
    // Hold each frame for its full period: the camera needs 2+ exposures per frame.
    const wait = Math.max(0, period - (performance.now() - started));
    sendState.timer = setTimeout(tick, wait);
  };
  tick();
}

function updateSendStats(meta) {
  const el = (performance.now() - sendState.t0) / 1000;
  const fps = sendState.drawn / el;
  const sym = sendState.drawn * (meta.grid * meta.grid);
  const pct = Math.min(100, (100 * sym) / meta.blocks);
  $("sendStats").innerHTML =
    `<b>${meta.name}</b> ${fmt(meta.size)} · ${meta.qr} ×${meta.grid}×${meta.grid} · ` +
    `${sendState.drawn} frames @ ${fps.toFixed(1)} fps · ` +
    `${((sym * meta.block_bytes) / el / 1024).toFixed(0)} KB/s out · ` +
    `pass ${pct.toFixed(0)}% (keep going until the receiver says done)`;
}

/* =============================================================== RECEIVE */
const recvState = { id: null, stream: null, running: false, t0: 0, frames: 0 };

async function listCams() {
  try {
    const devs = await navigator.mediaDevices.enumerateDevices();
    const cams = devs.filter((d) => d.kind === "videoinput");
    $("cam").innerHTML = cams
      .map((c, i) => `<option value="${c.deviceId}">${c.label || "camera " + (i + 1)}</option>`)
      .join("") || `<option value="">default camera</option>`;
  } catch { /* permissions not granted yet: the default camera is fine */ }
}
listCams();

$("camStart").onclick = async () => {
  if (!navigator.mediaDevices?.getUserMedia) {
    return alert("This browser will not give a page camera access over plain HTTP.\n" +
                 "Open http://localhost:8770 (localhost is trusted) or serve over HTTPS.");
  }
  const want = {
    video: {
      deviceId: $("cam").value ? { exact: $("cam").value } : undefined,
      width: { ideal: 1920 }, height: { ideal: 1080 },   // more pixels = denser QR survives
      frameRate: { ideal: 30 },
    },
    audio: false,
  };
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia(want);
  } catch (e) {
    return alert("camera refused: " + e.message);
  }
  recvState.stream = stream;
  const v = $("video");
  v.srcObject = stream;
  await v.play();
  await listCams();

  const r = await fetch("/api/recv", { method: "POST" });   // tiling is auto-detected
  const s = await r.json();
  recvState.id = s.id;
  recvState.running = true;
  recvState.t0 = performance.now();
  recvState.frames = 0;
  $("camStart").disabled = true;
  $("camStop").disabled = false;
  $("result").hidden = true;
  captureLoop();
};

$("camStop").onclick = () => stopCamera();

function stopCamera() {
  recvState.running = false;
  recvState.stream?.getTracks().forEach((t) => t.stop());
  $("camStart").disabled = false;
  $("camStop").disabled = true;
}

/* One frame in flight at a time. Grab -> grayscale -> POST -> progress -> repeat. */
async function captureLoop() {
  const v = $("video"), c = $("grab");
  const ctx = c.getContext("2d", { alpha: false, willReadFrequently: true });

  while (recvState.running) {
    const w = v.videoWidth, h = v.videoHeight;
    if (!w) { await new Promise((r) => setTimeout(r, 100)); continue; }
    if (c.width !== w) { c.width = w; c.height = h; }
    ctx.drawImage(v, 0, 0, w, h);
    const rgba = ctx.getImageData(0, 0, w, h).data;

    // Pack to one byte per pixel. Luma is a cheap average: QR only needs contrast, and
    // this keeps the POST 4x smaller than sending RGBA.
    const gray = new Uint8Array(w * h);
    for (let i = 0, j = 0; j < gray.length; i += 4, j++) {
      gray[j] = (rgba[i] * 77 + rgba[i + 1] * 150 + rgba[i + 2] * 29) >> 8;
    }

    let st;
    try {
      const r = await fetch(`/api/feed?s=${recvState.id}&w=${w}&h=${h}`,
                            { method: "POST", body: gray });
      if (!r.ok) throw new Error(await r.text());
      st = await r.json();
    } catch (e) {
      $("recvStats").textContent = "receiver stopped: " + e.message;
      stopCamera();
      return;
    }
    recvState.frames++;
    paintProgress(st);
    if (st.ready) {
      $("dl").href = st.download;
      $("dl").setAttribute("download", st.name || "received.bin");
      $("result").hidden = false;
      $("barText").textContent = "complete — verified";
      stopCamera();
      return;
    }
  }
}

function paintProgress(st) {
  const el = (performance.now() - recvState.t0) / 1000;
  const pct = (st.progress || 0) * 100;
  $("barFill").style.width = pct.toFixed(1) + "%";
  const sym = st.symbols_new || 0, k = st.blocks_total || 0;
  const rate = sym / Math.max(el, 0.001);
  const eta = rate > 0.5 && k ? (k * 1.05 - sym) / rate : NaN;
  $("barText").textContent = k
    ? `${pct.toFixed(1)}% · ${sym}/${k} symbols · ETA ${isFinite(eta) ? (eta / 60).toFixed(1) + " min" : "—"}`
    : "looking for QR codes…";
  const hit = st.frames_seen ? (st.frames_with_data / st.frames_seen) * 100 : 0;
  $("recvStats").innerHTML =
    `${st.name ? `<b>${st.name}</b> ${fmt(st.size || 0)} · ` : ""}` +
    `camera ${(recvState.frames / Math.max(el, 0.001)).toFixed(1)} fps · ` +
    `${rate.toFixed(1)} symbols/s · ${st.duplicates || 0} dup · ` +
    `${hit.toFixed(0)}% of frames usable` +
    (hit < 50 && st.frames_seen > 20
      ? ` <span class="warn">— get closer, steady the laptops, or ask the sender for a lower profile</span>`
      : "");
}

/* The CLI sender opens this page with #send=<id>: it already uploaded the file itself. */
(async function fromHash() {
  const m = location.hash.match(/send=([0-9a-f]+)/);
  if (!m) return;
  const r = await fetch(`/api/status?s=${m[1]}`);
  if (!r.ok) return;
  const s = await r.json();
  sendState.id = s.id;
  sendState.t0 = performance.now();
  $("file").disabled = $("profile").disabled = $("start").disabled = true;
  $("start").textContent = "sending (started from the CLI)";
  $("fs").disabled = $("stop").disabled = false;
  $("plan").textContent = `${s.name} · ${fmt(s.size)} · ${s.qr} ×${s.grid}×${s.grid} · ` +
                          `one pass ≈ ${(s.one_pass_s / 60).toFixed(1)} min`;
  playFrames(s);
})();
