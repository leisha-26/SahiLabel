/* SahiLabel - label checker app. No framework, no build step. Text is always inserted with textContent. */
(() => {
"use strict";
const CFG = window.APP_CONFIG || {};
const API = (CFG.API_URL || "").replace(/\/+$/, "");
const $ = (id) => document.getElementById(id);
const MAX_IMAGES = 3;
const S = { lang: "en", langs: [], en: {}, i18n: {}, ui: {}, files: [], flags: {}, last: null, audio: null, speaking: false, prepared: [], badIdx: [] };
const t = (k) => (S.ui[k] != null ? S.ui[k] : (S.en[k] != null ? S.en[k] : k));

/* ---------- network ---------- */
async function getJSON(u) { const r = await fetch(u); if (!r.ok) throw new Error(u); return r.json(); }
async function post(path, body) {
  const r = await fetch(API + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  let data = {}; try { data = await r.json(); } catch (_) { /* empty body */ }
  return { ok: r.ok, status: r.status, data };
}

/* ---------- screen text and language ---------- */
function applyUI() {
  document.querySelectorAll("[data-i18n]").forEach((el) => { el.textContent = t(el.dataset.i18n); });
  document.querySelectorAll("[data-i18n-label]").forEach((el) => el.setAttribute("aria-label", t(el.dataset.i18nLabel)));
  $("camera-text").textContent = t(S.files.length ? "add_photo" : "take_photo");
  $("listen-text").textContent = t(S.speaking ? "stop" : "listen");
  $("ui-note").hidden = !(S.lang !== "en" && !S.i18n[S.lang]);
}
async function loadMachineUI(code) {
  const key = "ui:" + code + ":" + (CFG.UI_VERSION || 1);
  try { const c = localStorage.getItem(key); if (c) return Object.assign({}, S.en, JSON.parse(c)); } catch (_) { /* private mode */ }
  const keys = Object.keys(S.en).filter((k) => k !== "app_name");
  try {
    const r = await post("/translate", { texts: keys.map((k) => S.en[k]), target: code });
    if (r.ok && r.data.ok !== false && Array.isArray(r.data.texts)) {
      const m = {}; keys.forEach((k, i) => { m[k] = r.data.texts[i]; });
      try { localStorage.setItem(key, JSON.stringify(m)); } catch (_) { /* ignore */ }
      return Object.assign({}, S.en, m);
    }
  } catch (_) { /* offline: fall back to English */ }
  return S.en;
}
async function setLanguage(code) {
  const info = S.langs.find((l) => l.code === code) || S.langs[0];
  S.lang = info.code;
  try { localStorage.setItem("lang", S.lang); } catch (_) { /* ignore */ }
  document.documentElement.lang = info.code;
  document.documentElement.dir = info.rtl ? "rtl" : "ltr";
  $("lang").value = info.code;
  S.ui = info.code === "en" ? S.en : (S.i18n[info.code] ? Object.assign({}, S.en, S.i18n[info.code]) : await loadMachineUI(info.code));
  stopSpeech();
  applyUI();
  if (S.last && S.last.extraction && !$("result").hidden) await recheck();
}
function pickStartLanguage() {
  let saved = null; try { saved = localStorage.getItem("lang"); } catch (_) { /* ignore */ }
  if (saved && S.langs.some((l) => l.code === saved)) return saved;
  for (const n of (navigator.languages || [navigator.language || "en"])) {
    const base = String(n).toLowerCase().split("-")[0];
    if (S.langs.some((l) => l.code === base)) return base;
  }
  return "en";
}

/* ---------- screens ---------- */
function show(name) { ["start", "working", "result", "error"].forEach((id) => { $(id).hidden = id !== name; }); window.scrollTo(0, 0); }
function showError(key) { $("error-text").textContent = t(key); show("error"); }

/* ---------- photos ---------- */
function renderThumbs() {
  const ul = $("thumbs"); ul.textContent = ""; $("quality-warn").hidden = true;
  S.files.forEach((f, i) => {
    const li = document.createElement("li"), img = document.createElement("img"), b = document.createElement("button");
    img.src = f.url; img.alt = ""; b.type = "button"; b.textContent = "×"; b.setAttribute("aria-label", t("remove_photo"));
    b.addEventListener("click", () => { URL.revokeObjectURL(f.url); S.files.splice(i, 1); renderThumbs(); });
    li.append(img, b); ul.append(li);
  });
  $("btn-check").hidden = !S.files.length || !$("quality-warn").hidden;
  $("camera-text").textContent = t(S.files.length ? "add_photo" : "take_photo");
}
function addFiles(list) {
  for (const file of Array.from(list)) {
    if (S.files.length >= MAX_IMAGES) break;
    if (file.type && file.type.startsWith("image/")) S.files.push({ file, url: URL.createObjectURL(file) });
  }
  renderThumbs();
}
/* ---------- getting the photo ready: brighten, cut into enlarged tiles, check sharpness ----------
   The server reads the label TWICE at the same time: (1) the whole photo, (2) enlarged tiles that cover the whole photo,
   so tiny print (MRP, phone, e-mail, address) is read at full sharpness. Nothing is sent one after another any more. */
const SEND_BUDGET = 3.8e6;                         // all photos + tiles together; the server accepts 4.1 MB
const BLUR_MIN = 0.03;                             // sharpness score under this = very blurry (sharp text scores 1 or more). Tune with your own photos.
const DEBUG = /[?&]debug/.test(location.search);      // open the app with ?debug at the end of the address to see why a label was not cleared
const MIN_LONG_SIDE = 1000;                        // a photo whose longer side is under this (pixels) has too little detail for small print
const DARK_MIN = 28;                               // average brightness (0-255) under this = too dark to rescue
async function loadBitmap(file) {
  try { return await createImageBitmap(file, { imageOrientation: "from-image" }); }
  catch (_) { return await new Promise((res, rej) => { const i = new Image(); i.onload = () => res(i); i.onerror = rej; i.src = URL.createObjectURL(file); }); }
}
function grid(cols, rows, ov) {                     // overlapping tiles as fractions [x, y, w, h]; bottom row first (small print is usually there)
  const tw = 1 / (cols - (cols - 1) * ov), th = 1 / (rows - (rows - 1) * ov), out = [];
  for (let r = rows - 1; r >= 0; r--) for (let c = 0; c < cols; c++)
    out.push([cols > 1 ? c * (1 - tw) / (cols - 1) : 0, rows > 1 ? r * (1 - th) / (rows - 1) : 0, tw, th]);
  return out;
}
function autoLevels(c) {                            // dim or flat photo -> stretch brightness range and lift shadows (works on every browser, unlike ctx.filter)
  const g = c.getContext("2d", { willReadFrequently: true });
  const img = g.getImageData(0, 0, c.width, c.height), d = img.data, hist = new Uint32Array(256);
  let n = 0, sum = 0;
  for (let i = 0; i < d.length; i += 16) { const y = (d[i] * 299 + d[i + 1] * 587 + d[i + 2] * 114) / 1000 | 0; hist[y]++; sum += y; n++; }
  let acc = 0, lo = 0, hi = 255;
  for (let v = 0; v < 256; v++) { acc += hist[v]; if (acc >= n * 0.01) { lo = v; break; } }
  acc = 0; for (let v = 255; v >= 0; v--) { acc += hist[v]; if (acc >= n * 0.01) { hi = v; break; } }
  const span = Math.max(40, hi - lo), mean = sum / n;
  if (mean >= 110 && span >= 170) return;           // already well lit
  const m = Math.max(10, Math.min(245, (mean - lo) * 255 / span));
  const gamma = Math.max(0.5, Math.min(1, Math.log(125 / 255) / Math.log(m / 255)));
  const lut = new Uint8ClampedArray(256);
  for (let v = 0; v < 256; v++) lut[v] = 255 * Math.pow(Math.max(0, Math.min(1, (v - lo) / span)), gamma);
  for (let i = 0; i < d.length; i += 4) { d[i] = lut[d[i]]; d[i + 1] = lut[d[i + 1]]; d[i + 2] = lut[d[i + 2]]; }
  g.putImageData(img, 0, 0);
}
function cropCanvas(bmp, f, maxSide, enhance) {
  const W = bmp.width, H = bmp.height;
  const sx = Math.round(W * f[0]), sy = Math.round(H * f[1]);
  const sw = Math.max(1, Math.min(W - sx, Math.round(W * f[2]))), sh = Math.max(1, Math.min(H - sy, Math.round(H * f[3])));
  const sc = Math.min(1, maxSide / Math.max(sw, sh));
  const c = document.createElement("canvas"); c.width = Math.max(1, Math.round(sw * sc)); c.height = Math.max(1, Math.round(sh * sc));
  const g = c.getContext("2d", { willReadFrequently: true });
  g.imageSmoothingEnabled = true; g.imageSmoothingQuality = "high";
  g.drawImage(bmp, sx, sy, sw, sh, 0, 0, c.width, c.height);
  if (enhance) autoLevels(c);
  return c;
}
async function encode(c, q) {
  const blob = await new Promise((r) => c.toBlob(r, "image/jpeg", q));
  const data = await new Promise((r) => { const fr = new FileReader(); fr.onload = () => r(String(fr.result).split(",")[1]); fr.readAsDataURL(blob); });
  return { data, type: "image/jpeg", bytes: Math.round(data.length * 0.75) };
}
async function encodeFit(c, maxBytes, q) {          // keep the letters sharp: lower the JPEG quality first, shrink only as a last step
  let e = await encode(c, q);
  while (e.bytes > maxBytes && q > 0.58) { q -= 0.08; e = await encode(c, q); }
  if (e.bytes > maxBytes) {
    const k = Math.max(0.5, Math.sqrt(maxBytes / e.bytes) * 0.95), s = document.createElement("canvas");
    s.width = Math.round(c.width * k); s.height = Math.round(c.height * k);
    const g = s.getContext("2d"); g.imageSmoothingQuality = "high"; g.drawImage(c, 0, 0, s.width, s.height);
    e = await encode(s, 0.7);
  }
  return e;
}
async function prepare(bmps) {
  const n = bmps.length, images = [], tiles = [];
  let used = 0;
  for (const b of bmps) { const e = await encodeFit(cropCanvas(b, [0, 0, 1, 1], n === 1 ? 1800 : 1500, true), 0.55e6, 0.82); images.push(e); used += e.bytes; }
  const plan = n === 1 ? grid(3, 2, 0.2) : n === 2 ? grid(2, 2, 0.2) : grid(1, 2, 0.2);   // the tiles always cover the whole photo
  const per = Math.min(0.42e6, Math.max(0.12e6, (SEND_BUDGET - used) / (n * plan.length)));
  for (const b of bmps) for (const f of plan) tiles.push(await encodeFit(cropCanvas(b, f, 1400, true), per, 0.8));
  return { images, tiles };
}
function sharpness(bmp) {                           // Laplacian variance on a 640 px copy, divided by the brightness spread
  const W = 640, H = Math.max(8, Math.round(bmp.height * W / bmp.width));
  const c = document.createElement("canvas"); c.width = W; c.height = H;
  const g = c.getContext("2d", { willReadFrequently: true }); g.imageSmoothingQuality = "high"; g.drawImage(bmp, 0, 0, W, H);
  const d = g.getImageData(0, 0, W, H).data, y = new Float32Array(W * H);
  let s = 0, s2 = 0;
  for (let i = 0, p = 0; p < y.length; i += 4, p++) { const v = (d[i] * 299 + d[i + 1] * 587 + d[i + 2] * 114) / 1000; y[p] = v; s += v; s2 += v * v; }
  const mean = s / y.length, variance = Math.max(1, s2 / y.length - mean * mean);
  let ls = 0, l2 = 0, cnt = 0;
  for (let r = 1; r < H - 1; r++) for (let q = 1; q < W - 1; q++) { const p = r * W + q, l = 4 * y[p] - y[p - 1] - y[p + 1] - y[p - W] - y[p + W]; ls += l; l2 += l * l; cnt++; }
  return { sharp: (l2 / cnt - (ls / cnt) * (ls / cnt)) / variance, mean };
}
function photoProblem(bmp) {                        // null = fine, otherwise "dark", "blurry" or "small"
  const { sharp, mean } = sharpness(bmp);
  const small = Math.max(bmp.width, bmp.height) < MIN_LONG_SIDE;
  if (/[?&]debug/.test(location.search)) console.log("photo check", { sharp: +sharp.toFixed(3), mean: Math.round(mean) });
  return mean < DARK_MIN ? "dark" : (sharp < BLUR_MIN ? "blurry" : (small ? "small" : null));
}

/* ---------- checking ---------- */
function loadScript(src) { return new Promise((res, rej) => { const s = document.createElement("script"); s.src = src; s.onload = res; s.onerror = rej; document.head.appendChild(s); }); }
function ocrCanvas(bmp, f) {                        // crop at the camera's full size, enlarge small pieces, grey, stretch contrast, flip light-on-dark text
  const W = bmp.width, H = bmp.height;
  const sx = Math.round(W * f[0]), sy = Math.round(H * f[1]);
  const sw = Math.max(1, Math.min(W - sx, Math.round(W * f[2]))), sh = Math.max(1, Math.min(H - sy, Math.round(H * f[3])));
  let sc = Math.min(3, Math.max(1, 2400 / sw));
  while (sw * sh * sc * sc > 8e6 && sc > 1) sc -= 0.25;
  const c = document.createElement("canvas"); c.width = Math.round(sw * sc); c.height = Math.round(sh * sc);
  const g = c.getContext("2d", { willReadFrequently: true });
  g.imageSmoothingEnabled = true; g.imageSmoothingQuality = "high";
  g.drawImage(bmp, sx, sy, sw, sh, 0, 0, c.width, c.height);
  const img = g.getImageData(0, 0, c.width, c.height), d = img.data, hist = new Uint32Array(256), n = d.length / 4;
  for (let i = 0; i < d.length; i += 4) { const y = (d[i] * 299 + d[i + 1] * 587 + d[i + 2] * 114) / 1000 | 0; d[i] = y; hist[y]++; }
  let acc = 0, lo = 0, hi = 255;
  for (let v = 0; v < 256; v++) { acc += hist[v]; if (acc >= n * 0.02) { lo = v; break; } }
  acc = 0; for (let v = 255; v >= 0; v--) { acc += hist[v]; if (acc >= n * 0.02) { hi = v; break; } }
  const span = Math.max(40, hi - lo); let sum = 0;
  for (let i = 0; i < d.length; i += 4) { const y = Math.max(0, Math.min(255, (d[i] - lo) * 255 / span)); d[i] = y; sum += y; }
  const invert = sum / n < 110;
  for (let i = 0; i < d.length; i += 4) { const y = invert ? 255 - d[i] : d[i]; d[i] = d[i + 1] = d[i + 2] = y; d[i + 3] = 255; }
  g.putImageData(img, 0, 0);
  return c;
}
async function ocrFallback(bmps) {                  // used only if the AI reader (Bedrock) is unavailable
  if (!window.Tesseract) await loadScript("https://cdn.jsdelivr.net/npm/tesseract.js@5.1.1/dist/tesseract.min.js");
  const wAll = await window.Tesseract.createWorker("eng+hin");   // whole photo: English and Hindi
  const wSmall = await window.Tesseract.createWorker("eng");     // small pieces: English only (best for numbers, e-mail, MRP)
  try {
    await wAll.setParameters({ tessedit_pageseg_mode: "3", preserve_interword_spaces: "1" });
    await wSmall.setParameters({ tessedit_pageseg_mode: "11", preserve_interword_spaces: "1" });
    const uniq = (set, out) => (txt) => String(txt || "").split("\n").forEach((l) => { const k = l.trim().toLowerCase().replace(/\s+/g, " "); if (k && !set.has(k)) { set.add(k); out.push(l.trim()); } });
    const seen = new Set(), mainLines = [], extraLines = [], conf = [];
    const takeMain = uniq(seen, mainLines), takeExtra = uniq(seen, extraLines);
    const tiles = grid(4, 4, 0.2), perPhoto = Math.max(4, Math.floor(8 / bmps.length));   // small print is usually in the lower rows: they come first
    for (const bmp of bmps) {
      const a = await wAll.recognize(ocrCanvas(bmp, [0, 0, 1, 1])); takeMain(a.data.text); conf.push(a.data.confidence);
      for (const f of tiles.slice(0, perPhoto)) { const r = await wSmall.recognize(ocrCanvas(bmp, f)); takeExtra(r.data.text); }
    }
    // "text" and the confidence come from the whole photos only, exactly as before, so a blurry photo still gets "retake";
    // "extraText" (the enlarged pieces) is only used to FIND tiny details such as MRP, phone and e-mail.
    return post("/check-text", { text: mainLines.join("\n"), extraText: extraLines.join("\n"), ocrConfidence: conf.reduce((x, y) => x + y, 0) / conf.length, flags: S.flags, language: S.lang });
  } finally { try { await wAll.terminate(); await wSmall.terminate(); } catch (_) { /* ignore */ } }
}
function warnBad(problems) {                        // tell the user BEFORE the upload, so no time is wasted on a photo that cannot be read
  S.badIdx = problems.map((p, i) => (p ? i : -1)).filter((i) => i >= 0);
  const kinds = problems.filter(Boolean);
  $("quality-text").textContent = t(kinds.includes("blurry") ? "quality_blurry" : (kinds.includes("dark") ? "quality_dark" : "quality_small"));
  $("quality-warn").hidden = false; $("btn-check").hidden = true;
}
function retakeNow() { reset(); $("file-camera").click(); }
function retakeBad() {                              // drop only the bad photo(s), keep the good ones, open the camera
  const bad = new Set(S.badIdx || []);
  S.files = S.files.filter((f, i) => { if (bad.has(i)) { URL.revokeObjectURL(f.url); return false; } return true; });
  renderThumbs(); $("file-camera").click();
}
async function check(force) {
  if (!S.files.length) return;
  show("working");
  try {
    const bmps = await Promise.all(S.files.map((f) => loadBitmap(f.file)));
    const problems = bmps.map(photoProblem);
    if (force !== true && problems.some(Boolean)) { show("start"); warnBad(problems); return; }
    const quality = { small: problems.includes("small"), blurry: problems.includes("blurry"), dark: problems.includes("dark") };  // measured on the phone: the server does not trust its own opinion of the photo more than this
    const { images, tiles } = await prepare(bmps);
    S.prepared = images;
    const strip = (a) => a.map(({ data, type }) => ({ data, type }));
    let r = await post("/check-image", { images: strip(images), tiles: strip(tiles), flags: S.flags, language: S.lang, quality, debug: DEBUG });
    if (r.status === 502 && r.data.fallback) r = await ocrFallback(bmps);
    if (!r.ok) throw new Error(r.data.error || "failed");
    render(r.data);
  } catch (_) { showError(navigator.onLine ? "error_generic" : "error_offline"); }
}
async function recheck() {
  if (!S.last || !S.last.extraction) return;
  try {
    const r = await post("/recheck", { extraction: S.last.extraction, flags: S.flags, language: S.lang, debug: DEBUG });
    if (!r.ok) throw new Error("failed");
    render(r.data);
  } catch (_) { showError(navigator.onLine ? "error_generic" : "error_offline"); }
}

/* ---------- result ---------- */
function fillItems(id, items, withFix) {
  const ul = $(id); ul.textContent = "";
  items.forEach((m) => {
    const li = document.createElement("li"); li.append(document.createTextNode(m.message || ""));
    if (withFix && m.fix) { const s = document.createElement("span"); s.className = "fix"; const b = document.createElement("b"); b.textContent = t("fix") + ": "; s.append(b, document.createTextNode(m.fix)); li.append(s); }
    ul.append(li);
  });
}
function showDebug(res) {
  const box = $("debug"); if (!box) return;
  box.hidden = !(DEBUG && res.debug);
  if (!box.hidden) {
    const langs = "speechSynthesis" in window ? Array.from(new Set(window.speechSynthesis.getVoices().map((v) => v.lang))).sort() : [];
    $("debug-body").textContent = JSON.stringify(Object.assign({}, res.debug, { voices_on_this_device: langs }), null, 1);
  }
}
function render(res) {
  showDebug(res);
  S.last = res; stopSpeech();
  const L = res.localized, E = res.english || {}, v = res.verdict;
  $("stamp").className = "stamp v-" + v; $("stamp-word").textContent = t("verdict_" + v);
  $("headline").textContent = (L && L.headline) || E.headline || "";
  const missing = L ? L.missing : (res.missing || []), toCheck = L ? L.to_check : (res.to_check || []);
  const tips = L ? L.retake_tips : (res.retake_tips || []);
  fillItems("missing-list", missing, true); $("missing-block").hidden = !missing.length;
  fillItems("check-list", toCheck, false); $("check-block").hidden = !toCheck.length;
  const rl = $("retake-list"); rl.textContent = ""; tips.forEach((x) => { const li = document.createElement("li"); li.textContent = x; rl.append(li); });
  $("retake-block").hidden = !tips.length;
  // follow-up yes/no questions (for example: is this food?)
  const qs = v === "RETAKE_PHOTO" ? [] : (res.needs_confirmation || []);
  const ql = $("q-list"); ql.textContent = "";
  qs.forEach((q, i) => {
    const d = document.createElement("div"); d.className = "q";
    const s = document.createElement("span"); s.textContent = (L && L.questions && L.questions[i]) || q.question; d.append(s);
    [[true, "yes"], [false, "no"]].forEach(([val, key]) => {
      const b = document.createElement("button"); b.type = "button"; b.className = "btn"; b.textContent = t(key);
      b.addEventListener("click", () => { S.flags[q.flag] = val; recheck(); }); d.append(b);
    });
    ql.append(d);
  });
  $("questions").hidden = !qs.length;
  // translation honesty: say when it is machine translated, and always keep English one tap away
  const mt = $("machine-note");
  if (L && L.ok === false) { mt.textContent = t("translation_failed"); mt.hidden = false; }
  else if (L && (L.quality === "fair" || L.quality === "basic")) { mt.textContent = t("machine_note"); mt.hidden = false; }
  else mt.hidden = true;
  const eng = $("english"), eb = $("english-body"); eb.textContent = "";
  if (L) {
    [E.headline].concat((res.missing || []).map((m) => m.message + (m.fix ? " Fix: " + m.fix : ""))).filter(Boolean)
      .forEach((x) => { const p = document.createElement("p"); p.textContent = x; eb.append(p); });
    eng.hidden = false;
  } else eng.hidden = true;
  const ex = res.extraction || {};
  $("btn-retake").hidden = !(v === "RETAKE_PHOTO" || v === "NO_LABEL" || (ex.unreadable_fields || []).length > 0 || res.readability === "poor");
  $("btn-again").classList.toggle("primary", $("btn-retake").hidden);
  $("rules-date").textContent = res.rules_as_of || "";
  $("voice-note").hidden = true;
  show("result");
}

/* ---------- voice ---------- */
function setSpeaking(on) { S.speaking = on; $("listen-text").textContent = t(on ? "stop" : "listen"); }
function stopSpeech() {
  if (S.audio) { try { S.audio.pause(); } catch (_) { /* ignore */ } S.audio = null; }
  if ("speechSynthesis" in window) window.speechSynthesis.cancel();
  setSpeaking(false);
}
function getVoices() {
  return new Promise((res) => {
    const g = () => window.speechSynthesis.getVoices(); const v = g();
    if (v.length) return res(v);
    let done = false; const fin = () => { if (!done) { done = true; res(g()); } };
    window.speechSynthesis.addEventListener("voiceschanged", fin, { once: true }); setTimeout(fin, 3000);   // phones load their voices late
  });
}
async function browserSpeak(text, bcp) {
  if (!("speechSynthesis" in window)) return false;
  const voices = await getVoices(), want = bcp.toLowerCase(), base = want.split("-")[0];
  const v = voices.find((x) => x.lang.toLowerCase().replace("_", "-") === want) || voices.find((x) => x.lang.toLowerCase().startsWith(base));
  // If the voice list shows nothing for this language, still ask the browser for the language: many browsers can speak
  // a language they do not list, and they report an error if they cannot. We only say "not available" after a real try.
  return new Promise((res) => {
    const u = new SpeechSynthesisUtterance(text); if (v) u.voice = v; u.lang = v ? v.lang : bcp; u.rate = 0.95;
    let started = false, finished = false, timer = null;
    const done = (ok) => { if (!finished) { finished = true; clearTimeout(timer); res(ok); } };
    timer = setTimeout(() => { if (!started) { window.speechSynthesis.cancel(); done(false); } }, v ? 6000 : 2500);
    u.onstart = () => { started = true; };
    u.onend = () => done(true);
    u.onerror = (e) => done(!!(e && (e.error === "interrupted" || e.error === "canceled")) || started);   // stopped by the user = fine
    window.speechSynthesis.cancel(); window.speechSynthesis.speak(u);
  });
}
function playAudio(a, b64, mime) {
  return new Promise((res, rej) => { a.src = "data:" + mime + ";base64," + b64; a.onended = () => res(); a.onerror = () => rej(new Error("audio")); a.play().catch(rej); });
}
async function speak(text, lang) {
  const info = S.langs.find((l) => l.code === lang) || S.langs[0];
  S.audio = new Audio();                       // created inside the tap, so phones allow it to play
  setSpeaking(true); $("voice-note").hidden = true;
  try {
    if (info.polly) {
      const r = await post("/speak", { text, language: lang });
      if (r.ok && r.data.audio) { await playAudio(S.audio, r.data.audio, r.data.mime); return; }
    }
    if (!(await browserSpeak(text, info.bcp47))) $("voice-note").hidden = false;
  } catch (_) {
    if (!(await browserSpeak(text, info.bcp47))) $("voice-note").hidden = false;
  } finally { S.audio = null; setSpeaking(false); }
}
function listen() {
  if (S.speaking) { stopSpeech(); return; }
  const r = S.last; if (!r) return;
  speak((r.localized && r.localized.spoken) || (r.english && r.english.spoken) || "", S.lang);
}
async function listenInHindi() {            // for languages the phone cannot speak: translate and use the Hindi voice
  const r = S.last; if (!r || !r.english) return;
  const tr = await post("/translate", { texts: [r.english.spoken], target: "hi" });
  if (tr.ok && tr.data.texts) speak(tr.data.texts[0], "hi");
}

/* ---------- start-up ---------- */
function reset() { S.files.forEach((f) => URL.revokeObjectURL(f.url)); S.files = []; S.flags = {}; S.last = null; S.prepared = []; S.badIdx = []; stopSpeech(); renderThumbs(); show("start"); }
async function init() {
  [S.langs, S.i18n] = await Promise.all([getJSON("languages.json"), getJSON("i18n.json")]);
  S.en = S.i18n.en;
  const sel = $("lang");
  S.langs.forEach((l) => { const o = document.createElement("option"); o.value = l.code; o.textContent = l.code === "en" ? "English" : l.native + " - " + l.name; sel.append(o); });
  sel.addEventListener("change", () => setLanguage(sel.value));
  $("btn-camera").addEventListener("click", () => $("file-camera").click());
  $("btn-gallery").addEventListener("click", () => $("file-gallery").click());
  ["file-camera", "file-gallery"].forEach((id) => $(id).addEventListener("change", (e) => { addFiles(e.target.files); e.target.value = ""; }));
  $("btn-check").addEventListener("click", () => check(false));
  $("btn-warn-retake").addEventListener("click", retakeBad);
  $("btn-warn-use").addEventListener("click", () => { $("quality-warn").hidden = true; check(true); });
  $("btn-retake").addEventListener("click", retakeNow);
  $("btn-listen").addEventListener("click", listen);
  $("btn-hindi").addEventListener("click", listenInHindi);
  $("btn-again").addEventListener("click", reset);
  $("btn-error-back").addEventListener("click", reset);
  if ("speechSynthesis" in window) window.speechSynthesis.getVoices();     // start loading this device's voices now
  await setLanguage(pickStartLanguage());
  show("start");
  fetch(API + "/health").then((r) => r.json()).then((h) => { $("rules-date").textContent = h.rulesAsOf || ""; }).catch(() => {});
  let deferred = null;
  window.addEventListener("beforeinstallprompt", (e) => { e.preventDefault(); deferred = e; $("btn-install").hidden = false; });
  $("btn-install").addEventListener("click", async () => { if (!deferred) return; deferred.prompt(); await deferred.userChoice; deferred = null; $("btn-install").hidden = true; });
  if ("serviceWorker" in navigator && (location.protocol === "https:" || location.hostname === "localhost")) navigator.serviceWorker.register("sw.js").catch(() => {});
}
init().catch(() => { document.body.textContent = "Could not start the app. Please reload."; });
})();
