"""The labeling page, its template and the stats page.

Split out of :mod:`tapo_monitor.labeling`, which re-exports everything.
"""

from __future__ import annotations

import html
import json
import re

from .labeling_i18n import DEFAULT_LANG, STRINGS, tr
from .labeling_report import (
    _box_headers,
    _box_recall_headers,
    _box_recall_note,
    _box_recall_rows,
    _box_rows,
    _box_summary,
    _day_night_note,
    _day_night_rows,
    _day_night_summary,
    _first_alert_rows,
    _first_alert_summary,
    _incident_notes,
    _incident_rows,
    _incident_summary,
    _stats_rows,
    _threshold_line,
    _verdict_lines,
    day_night_headers,
    first_alert_headers,
    incident_headers,
    stats_headers,
)

# ── HTTP ─────────────────────────────────────────────────────────────────────

PAGE_TEMPLATE = """<!doctype html>
<html lang="@@lang@@"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>@@page_title@@</title>
<style>
:root{--bg:#f6f6f4;--fg:#1d1d1b;--muted:#6b6b66;--card:#fff;--line:#ddd}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecece8;--muted:#9a9a94;
--card:#222220;--line:#333}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.4 system-ui,sans-serif}
main{max-width:1100px;margin:0 auto;padding:8px 16px 16px}
#stage{position:relative}
#boxes{position:absolute;pointer-events:none;display:none}
#lay{position:absolute;display:none;cursor:crosshair;touch-action:none}
body.nobox #boxes,body.nobox #lay{visibility:hidden}
#boxhelp{display:none;margin:4px 0;color:var(--muted);font-size:13px}
#buttons button.suggest{outline:3px solid #43a047}
#confirm{display:none;width:100%;margin-top:8px}
#img{display:block;width:100%;max-height:72vh;object-fit:contain;background:#000;
border-radius:6px}
#meta{display:flex;flex-wrap:wrap;gap:4px 16px;margin:8px 0;color:var(--muted)}
#meta b{color:var(--fg)}
#buttons{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
#buttons2{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px}
button{font:inherit;font-size:18px;padding:14px 8px;border:1px solid var(--line);
border-radius:8px;background:var(--card);color:var(--fg);cursor:pointer}
button:disabled{opacity:.4}
kbd{font-size:12px;color:var(--muted)}
header{display:flex;justify-content:space-between;align-items:center;padding:8px 16px;
max-width:1100px;margin:0 auto}
a{color:inherit}
#done{display:none;padding:48px 0;text-align:center}
</style></head><body>
<header><span id="progress">@@loading@@</span><a href="/stats">@@stats_link@@</a></header>
<main>
<div id="work">
<div id="stage"><img id="img" alt="@@img_alt@@">
<svg id="boxes" xmlns="http://www.w3.org/2000/svg"></svg>
<svg id="lay" xmlns="http://www.w3.org/2000/svg"></svg></div>
<div id="boxhelp">@@box_help@@</div>
<div id="meta"><span>@@camera@@ <b id="camera"></b></span><span id="time"></span>
<span>@@source@@ <b id="source"></b></span><span>@@person@@ <b id="score"></b> <span id="band">
</span></span><span>@@teacher@@ <b id="teacher"></b></span></div>
<div id="buttons">
<button data-label="person">@@btn_person@@ <kbd>1</kbd></button>
<button data-label="no_person">@@btn_no_person@@ <kbd>2</kbd></button>
<button data-label="unsure">@@btn_unsure@@ <kbd>3</kbd></button>
</div>
<button id="confirm">@@btn_confirm@@ <kbd>Enter</kbd></button>
<div id="buttons2">
<button id="skip">@@btn_skip@@ <kbd>@@key_space@@</kbd></button>
<button id="undo">@@btn_undo@@ <kbd>u</kbd></button>
</div>
</div>
<div id="done">@@done@@ <button id="undo2">@@undo_last@@</button></div>
</main>
<script>
const T = @@js_strings@@;
let current = null, busy = false;
const $ = id => document.getElementById(id);
function show(s) {
  current = s.frame;
  $("progress").textContent = s.remaining + " " + T.left + ", " + s.labeled + " " + T.labeled_n;
  $("undo").disabled = $("undo2").disabled = !s.can_undo;
  $("work").style.display = current ? "" : "none";
  $("done").style.display = current ? "none" : "block";
  if (!current) return;
  $("img").src = "/image/" + current.path.split("/").map(encodeURIComponent).join("/");
  $("camera").textContent = current.camera || T.unknown;
  $("time").textContent = current.time || "";
  $("source").textContent = current.source + (current.verdict ? " (" + current.verdict + ")" : "");
  $("score").textContent = current.score == null ? T.na : current.score.toFixed(2);
  $("teacher").textContent = current.teacher == null ? T.na : current.teacher.toFixed(2);
  $("band").textContent = "(" + (T["band_" + current.band] || current.band) + ")";
  loadBoxes(current.path);
  startBoxes();
}
// ---- opt-in box labeling: only frames whose index record carries "boxes" ----
let marks = [], drawn = [], sel = -1, drag = null;
const HUES = [210, 28, 280, 160, 330, 55, 190];
function modelHue(m) {
  const names = (current.boxes || []).map(b => b[5]).filter((v, i, a) => a.indexOf(v) === i).sort();
  return HUES[Math.max(0, names.indexOf(m)) % HUES.length];
}
function allBoxes() {
  const out = [];
  ((current && current.boxes) || []).forEach((b, i) =>
    out.push({box: b.slice(0, 4), score: b[4], model: b[5], state: marks[i], src: "model", i}));
  drawn.forEach((d, i) => out.push({box: d.box, state: d.state, src: "drawn", i}));
  return out;
}
function startBoxes() {
  const on = !!(current && current.boxes);
  marks = on ? current.boxes.map(() => "unset") : [];
  drawn = []; sel = -1; drag = null;
  $("boxhelp").style.display = $("confirm").style.display = on ? "block" : "none";
  drawLay();
}
function suggestion() {
  const st = allBoxes().map(b => b.state).filter(x => x !== "unset");
  if (st.includes("person")) return "person";
  return st.length ? "no_person" : null;
}
function drawLay() {
  const svg = $("lay"), img = $("img");
  svg.replaceChildren(); svg.style.display = "none";
  document.querySelectorAll("#buttons button").forEach(b =>
    b.classList.toggle("suggest", b.dataset.label === suggestion()));
  if (!current || !current.boxes || !img.clientWidth || !img.naturalWidth) return;
  const k = Math.min(img.clientWidth / img.naturalWidth, img.clientHeight / img.naturalHeight);
  const dw = img.naturalWidth * k, dh = img.naturalHeight * k;
  svg.style.left = img.offsetLeft + (img.clientWidth - dw) / 2 + "px";
  svg.style.top = img.offsetTop + (img.clientHeight - dh) / 2 + "px";
  svg.style.width = dw + "px"; svg.style.height = dh + "px";
  svg.setAttribute("viewBox", "0 0 " + dw + " " + dh);
  const boxes = allBoxes();
  if (drag && drag.cur) boxes.push({box: normBox(drag.start, drag.cur), state: "person",
                                    src: "drawing"});
  boxes.forEach((b, n) => {
    const hue = b.src === "model" ? modelHue(b.model) : 120;
    const alpha = b.src === "model" ? 0.35 + 0.65 * b.score : 1;
    const fill = b.state === "person" ? "rgba(67,160,71,.12)"
      : b.state === "no_person" ? "rgba(229,57,53,.12)" : "none";
    // Thin lines drawn just outside the box, so a distant person stays visible inside it.
    const isSel = b === boxes[sel], sw = isSel ? 3 : 1.5, pad = sw / 2 + 1;
    const x = b.box[0] * dw - pad, y = b.box[1] * dh - pad,
          w = (b.box[2] - b.box[0]) * dw + 2 * pad, h = (b.box[3] - b.box[1]) * dh + 2 * pad;
    const r = document.createElementNS(SVGNS, "rect");
    r.setAttribute("x", x); r.setAttribute("y", y); r.setAttribute("width", w);
    r.setAttribute("height", h); r.setAttribute("fill", fill);
    r.setAttribute("stroke", "hsl(" + hue + ",85%,50%)"); r.setAttribute("stroke-opacity", alpha);
    r.setAttribute("stroke-width", sw);
    if (b.src === "drawing") r.setAttribute("stroke-dasharray", "6 4");
    svg.appendChild(r);
    if (b.src === "drawing" || !isSel) return;   // the tag only on the selected box
    const t = document.createElementNS(SVGNS, "text");
    t.setAttribute("x", x + 3); t.setAttribute("y", Math.max(y - 4, 13));
    t.setAttribute("fill", "hsl(" + hue + ",85%,60%)"); t.setAttribute("font-size", 13);
    t.setAttribute("font-weight", "bold");
    const tag = b.src === "model" ? b.model + " " + b.score.toFixed(2) : T.box_drawn_tag;
    t.textContent = tag + " " + (b.state === "person" ? "\u2713" : b.state === "no_person"
      ? "\u2717" : "?");
    svg.appendChild(t);
  });
  svg.style.display = "block";
}
function normBox(a, b) {
  return [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[0], b[0]), Math.max(a[1], b[1])];
}
function layPoint(e) {
  const r = $("lay").getBoundingClientRect();
  return [Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)),
          Math.min(1, Math.max(0, (e.clientY - r.top) / r.height))];
}
const NEXT = {unset: "person", person: "no_person", no_person: "unset"};
function setState(b, state) {
  if (b.src === "model") marks[b.i] = state;
  else if (state === "unset") drawn.splice(b.i, 1);
  else drawn[b.i].state = state;
}
function hit(p) {
  let best = null, area = 9;
  allBoxes().forEach((b, n) => {
    const a = (b.box[2] - b.box[0]) * (b.box[3] - b.box[1]);
    if (p[0] >= b.box[0] && p[0] <= b.box[2] && p[1] >= b.box[1] && p[1] <= b.box[3]
        && a < area) { best = n; area = a; }
  });
  return best;
}
$("lay").addEventListener("pointerdown", e => {
  e.preventDefault(); drag = {start: layPoint(e), cur: null};
  $("lay").setPointerCapture(e.pointerId);
});
$("lay").addEventListener("pointermove", e => {
  if (!drag) return; drag.cur = layPoint(e); drawLay();
});
$("lay").addEventListener("pointerup", e => {
  if (!drag) return;
  const end = layPoint(e), moved = Math.hypot(end[0] - drag.start[0], end[1] - drag.start[1]);
  const d = drag; drag = null;
  if (moved >= 0.01) {
    const box = normBox(d.start, end);
    if ((box[2] - box[0]) > 0.005 && (box[3] - box[1]) > 0.005) {
      drawn.push({box, state: "person"}); sel = allBoxes().length - 1;
    }
  } else {
    const n = hit(end);
    if (n !== null) { const b = allBoxes()[n]; sel = n; setState(b, NEXT[b.state]); }
  }
  drawLay();
});
function boxPayload() {
  const out = [];
  marks.forEach((m, i) => { if (m !== "unset") out.push({source: "model", index: i, label: m}); });
  drawn.forEach(d => out.push({source: "drawn", box: d.box, label: d.state}));
  return out;
}
function selectNext(step) {
  const n = allBoxes().length;
  if (!n) return;
  sel = ((sel + step) % n + n) % n; drawLay();
}
function markSel(state) {
  const b = allBoxes()[sel];
  if (b) { setState(b, state); if (state === "unset" && b.src === "drawn") sel = -1; drawLay(); }
}
let boxData = null;
const SVGNS = "http://www.w3.org/2000/svg";
function drawBoxes() {
  const svg = $("boxes"), img = $("img");
  svg.replaceChildren();
  svg.style.display = "none";
  const d = boxData;
  if (!d || !d.available || !d.w || !d.h || !img.clientWidth) return;
  // The image is letterboxed (object-fit: contain): place the overlay on the drawn picture.
  const k = Math.min(img.clientWidth / d.w, img.clientHeight / d.h);
  const dw = d.w * k, dh = d.h * k;
  svg.style.left = img.offsetLeft + (img.clientWidth - dw) / 2 + "px";
  svg.style.top = img.offsetTop + (img.clientHeight - dh) / 2 + "px";
  svg.style.width = dw + "px"; svg.style.height = dh + "px";
  svg.setAttribute("viewBox", "0 0 " + d.w + " " + d.h);
  const stroke = Math.max(1, d.w / 800), font = Math.max(12, d.w / 50), pad = stroke / 2 + 1;
  d.person_boxes.forEach((b, i) => {
    const sc = d.person_scores[i];
    if (sc < 0.10 || b.length < 4) return;
    const color = sc >= 0.45 ? "#e53935" : "#fbc02d";
    const r = document.createElementNS(SVGNS, "rect");
    r.setAttribute("x", b[0] - pad); r.setAttribute("y", b[1] - pad);
    r.setAttribute("width", b[2] - b[0] + 2 * pad); r.setAttribute("height", b[3] - b[1] + 2 * pad);
    r.setAttribute("fill", "none"); r.setAttribute("stroke", color);
    r.setAttribute("stroke-width", stroke);
    const t = document.createElementNS(SVGNS, "text");
    t.setAttribute("x", b[0] + stroke); t.setAttribute("y", Math.max(b[1] - stroke, font));
    t.setAttribute("fill", color); t.setAttribute("font-size", font);
    t.setAttribute("font-weight", "bold"); t.textContent = sc.toFixed(2);
    svg.appendChild(r); svg.appendChild(t);
  });
  svg.style.display = "block";
}
async function loadBoxes(path) {
  boxData = null; drawBoxes();
  try {
    const r = await fetch("/api/boxes?path=" + encodeURIComponent(path));
    if (!r.ok || !current || current.path !== path) return;
    boxData = await r.json();
    drawBoxes();
  } catch (e) { /* the overlay is optional */ }
}
$("img").addEventListener("load", () => { drawBoxes(); drawLay(); });
window.addEventListener("resize", () => { drawBoxes(); drawLay(); });
async function call(url, body) {
  if (busy) return;
  busy = true;
  try {
    const r = await fetch(url, body === undefined ? {} :
      {method: "POST", headers: {"Content-Type": "application/json"},
       body: JSON.stringify(body)});
    if (r.ok) show(await r.json());
  } finally { busy = false; }
}
function label(l) {
  if (!current) return;
  const body = {path: current.path, label: l};
  if (current.boxes) { const bx = boxPayload(); if (bx.length) body.boxes = bx; }
  if (l === null && !body.boxes) return;
  call("/api/label", body);
}
$("confirm").onclick = () => label(null);
function skip() { if (current) call("/api/skip", {path: current.path}); }
function undo() { call("/api/undo", {}); }
document.querySelectorAll("[data-label]").forEach(b =>
  b.addEventListener("click", () => label(b.dataset.label)));
$("skip").onclick = skip; $("undo").onclick = undo; $("undo2").onclick = undo;
// Hold H to see the picture without any boxes.
document.addEventListener("keyup", e => {
  if (e.code === "KeyH") document.body.classList.remove("nobox"); });
window.addEventListener("blur", () => document.body.classList.remove("nobox"));
document.addEventListener("keydown", e => {
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.code === "KeyH") { e.preventDefault(); document.body.classList.add("nobox"); return; }
  // Physical keys (``code``), not typed characters: without Shift the top row of a Czech
  // layout types "+", "ě", "š", so ``e.key`` would never be "1", "2", "3".
  if (current && current.boxes) {
    if (e.key === "Tab") { e.preventDefault(); selectNext(e.shiftKey ? -1 : 1); return; }
    if (e.code === "KeyP") { e.preventDefault(); markSel("person"); return; }
    if (e.code === "KeyN") { e.preventDefault(); markSel("no_person"); return; }
    if (e.code === "KeyX" || e.key === "Delete") { e.preventDefault(); markSel("unset"); return; }
    if (e.key === "Enter") { e.preventDefault(); label(null); return; }
  }
  const map = {Digit1: "person", Numpad1: "person", Digit2: "no_person", Numpad2: "no_person",
               Digit3: "unsure", Numpad3: "unsure"};
  if (map[e.code]) { e.preventDefault(); label(map[e.code]); }
  else if (e.key === " " || e.code === "Space") { e.preventDefault(); skip(); }
  else if (e.code === "KeyU" || e.key === "u" || e.key === "Backspace") {
    e.preventDefault(); undo(); }
});
call("/api/next");
</script></body></html>
"""


JS_KEYS = ("left", "labeled_n", "unknown", "na", "band_gray", "band_low", "band_high",
           "band_none", "box_drawn_tag")


def page(lang=DEFAULT_LANG):
    """The labeling page in ``lang``."""
    out = PAGE_TEMPLATE.replace("@@js_strings@@", json.dumps(
        {key: tr(lang, key) for key in JS_KEYS}).replace("</", "<\\/"))
    out = out.replace("@@lang@@", lang if lang in STRINGS else DEFAULT_LANG)
    return re.sub(r"@@(\w+)@@", lambda m: tr(lang, m.group(1)), out)


PAGE = page()


def _html_table(headers, rows):
    head = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{html.escape(v)}</td>" for v in row) + "</tr>"
                   for row in rows)
    return f'<div class="wrap"><table><tr>{head}</tr>{body}</table></div>'


def stats_page(stats, lang=DEFAULT_LANG):
    """The ``/stats`` HTML: the same tables and lines the CLI prints."""
    def t(key):
        return tr(lang, key)

    extra = ""
    verdicts = _verdict_lines(stats, lang)
    if verdicts:
        extra += "<p>" + "<br>".join(html.escape(v.strip()) for v in verdicts) + "</p>"
    if "boxes" in stats:
        extra += (f"<h2>{t('h_boxes')}</h2>"
                  f"<p>{html.escape(_box_summary(stats['boxes'], lang))}</p>"
                  f"{_html_table(_box_headers(lang), _box_rows(stats['boxes'], lang))}")
        if stats["boxes"]["recall"]:
            extra += (f"<h3>{t('box_recall_head')}</h3>"
                      + _html_table(_box_recall_headers(lang),
                                    _box_recall_rows(stats["boxes"], lang))
                      + f"<p>{html.escape(_box_recall_note(stats['boxes'], lang))}</p>")
    if "day_night" in stats:
        extra += (f"<h2>{t('h_day_night')}</h2>"
                  f"<p>{html.escape(_day_night_summary(stats, lang))}</p>"
                  f"{_html_table(day_night_headers(lang), _day_night_rows(stats, lang))}"
                  f"<p>{html.escape(_day_night_note(lang))}</p>")
    section = stats.get("incidents")
    if section:
        extra += (f"<h2>{t('h_incidents')}</h2>"
                  f"<p>{html.escape(_incident_summary(section, lang))}</p>")
        if section["all"]["labeled"]:
            extra += (_html_table(incident_headers(lang), _incident_rows(section, lang))
                      + "<p>"
                      + "<br>".join(html.escape(n) for n in _incident_notes(section, lang))
                      + "</p>")
        else:
            extra += f"<p>{t('no_incident_html')}</p>"
        rows = _first_alert_rows(section, lang)
        if rows:
            extra += (f"<h2>{t('h_first_alert')}</h2>"
                      f"<p>{html.escape(_first_alert_summary(lang))}</p>"
                      f"{_html_table(first_alert_headers(lang), rows)}")
    return f"""<!doctype html>
<html lang="{lang if lang in STRINGS else DEFAULT_LANG}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{t('stats_title')}</title>
<style>
:root{{--bg:#f6f6f4;--fg:#1d1d1b;--line:#ddd}}
@media (prefers-color-scheme:dark){{:root{{--bg:#161615;--fg:#ecece8;--line:#333}}}}
body{{margin:0;background:var(--bg);color:var(--fg);font:15px/1.4 system-ui,sans-serif}}
main{{max-width:1100px;margin:0 auto;padding:16px}}
.wrap{{overflow-x:auto}}
table{{border-collapse:collapse}}
td,th{{padding:4px 10px;border-bottom:1px solid var(--line);text-align:left;
white-space:nowrap}}
a{{color:inherit}}
</style></head><body><main>
<p><a href="/">{t('back')}</a></p>
<h1>{t('stats_title')}</h1>
{_html_table(stats_headers(lang), _stats_rows(stats, lang))}
<p>{html.escape(_threshold_line(stats["threshold"], lang))}</p>
<p>{t('stats_footnote')}</p>
{extra}
</main></body></html>
"""
