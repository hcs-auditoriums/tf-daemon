// The Record page: choose inputs, record them (a WAV each), download the takes.
// The server's messages are described in tf_daemon/record/engine.py.

import { $, connectWs, el, loadItem, postJson, save } from "./common.js";
import { addCommands } from "./keys.js";

const METER_FLOOR = -60;   // dBFS at the meters' left end
const CLIP_DB = -0.1;
const CLIP_HOLD_MS = 3000;

let snap = null;           // the last state message
let takesSeen = null;      // the version of the takes list on the page
let busy = false;          // a start / stop is on its way
// Inputs left out, rather than chosen: a new page records everything.
const skipped = new Set(loadItem("record.skipped", "").split(",").filter(Boolean).map(Number));
const rows = new Map();    // input -> {row, box, name, bar, db, clipUntil}

const clock = (s) => `${Math.floor(s / 3600)}:${String(Math.floor(s / 60) % 60).padStart(2, "0")}:${String(Math.floor(s) % 60).padStart(2, "0")}`;
const about = (s) => (s >= 36000 ? `${Math.floor(s / 3600)} h` : s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.floor(s / 60) % 60} min` : `${Math.floor(s / 60)} min`);
const size = (b) => (b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(b / 1e6))} MB`);
const chosen = () => snap.inputs.map((i) => i.index).filter((i) => !skipped.has(i));

// ------------------------------------------------------------------ inputs

function inputRow(i) {
  const row = el("label", "rec-input");
  row.dataset.input = i.index;
  const box = el("input");
  box.type = "checkbox";
  box.onchange = () => choose([i.index], box.checked);
  const name = el("span", "rec-label");
  const meter = el("span", "meter audio");
  const bar = el("b");
  meter.append(bar);
  const db = el("span", "meter-val");
  row.append(box, el("span", "ch-num", String(i.index + 1)), name, meter, db);
  $("inputs").append(row);
  return { row, box, name, bar, db, clipUntil: 0 };
}

function choose(inputs, on) {
  for (const i of inputs) if (on) skipped.delete(i); else skipped.add(i);
  save("record.skipped", [...skipped].join(","));
  render();
}

function render() {
  if (!snap) return;
  const rec = snap.recording;
  const picked = rec ? rec.inputs : chosen();
  const on = new Set(picked), now = performance.now();
  for (const i of snap.inputs) {
    if (!rows.has(i.index)) rows.set(i.index, inputRow(i));
    const r = rows.get(i.index);
    r.name.textContent = i.label;
    r.box.checked = on.has(i.index);
    r.box.disabled = !!rec;
    r.row.classList.toggle("off", !on.has(i.index));
    r.row.classList.toggle("silent", i.peak_db <= -100);
    r.bar.style.width = `${Math.min(100, Math.max(0, 100 * (1 - i.peak_db / METER_FLOOR)))}%`;
    if (i.peak_db >= CLIP_DB) r.clipUntil = now + CLIP_HOLD_MS;
    const clip = now < r.clipUntil;
    r.row.classList.toggle("clip", clip);
    r.db.textContent = clip ? "CLIP" : i.peak_db <= -100 ? "–" : i.peak_db.toFixed(0);
  }
  $("count").textContent = `${picked.length} of ${snap.inputs.length}`;
  $("all").disabled = $("none").disabled = $("name").disabled = !!rec;

  const button = $("rec");
  button.textContent = rec ? "Stop" : "Record";
  button.classList.toggle("on", !!rec);
  document.querySelector(".rec-bar").classList.toggle("recording", !!rec);
  button.disabled = busy || (!rec && !picked.length);
  $("time").textContent = clock(rec ? rec.seconds : 0);
  document.title = rec ? "● Recording · tf-daemon" : "tf-daemon · Record";
  const left = picked.length ? `${about(snap.free_bytes / (picked.length * snap.track_rate))} left on disk` : "";
  $("info").textContent = rec?.name ? `${rec.name} · ${left}` : left;
  const problems = [snap.error];
  if (rec?.stalled) problems.push("No audio is arriving");
  if (rec?.lost_s) problems.push(`${rec.lost_s} s lost: the disk is too slow`);
  $("error").textContent = problems.filter(Boolean).join(" · ") || refused;
}

// ------------------------------------------------------------------ record / stop

let refused = "";   // why the last request didn't work

async function request(path, body) {
  busy = true;
  refused = "";
  render();
  const r = await postJson(path, body);
  busy = false;
  refused = r.ok ? "" : r.error;
  render();
  return r.ok;
}

async function toggle() {
  if (!snap || busy) return;
  if (!snap.recording) await request("/api/record/start", { inputs: chosen(), name: $("name").value });
  else {
    const { id } = snap.recording;   // the take being asked about: another may be recording by the answer
    if (confirm("Stop recording?") && await request("/api/record/stop", { id })) $("name").value = "";
  }
}

// ------------------------------------------------------------------ takes

function download(href, text) {
  const a = el("a", "rec-get", text);
  a.href = href;
  a.setAttribute("download", "");
  return a;
}

function takeRow(t) {
  const url = `/api/record/takes/${encodeURIComponent(t.id)}`;
  const d = el("details", "rec-take");
  d.dataset.take = t.id;
  const sum = el("summary");
  const when = new Date(t.started * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
  sum.append(el("span", "set-title", t.name || when));
  const facts = [t.name && when, clock(t.frames / t.samplerate), `${t.tracks.length} tracks`, size(t.bytes)];
  sum.append(el("span", "set-doc", facts.filter(Boolean).join(" · ")));
  if (!t.complete) sum.append(el("span", "badge", "cut off"));
  if (t.lost_frames) sum.append(el("span", "badge alert", `${(t.lost_frames / t.samplerate).toFixed(1)} s lost`));
  const tracks = el("div", "rec-tracks");
  t.tracks.forEach((tr, n) => {
    const a = download(`${url}/tracks/${n}`, `${tr.input + 1} ${tr.label}`);
    a.append(el("span", "set-doc", tr.peak_db <= -100 ? "silent" : `peak ${tr.peak_db.toFixed(0)} dB`));
    tracks.append(a);
  });
  const del = el("button", "", "Delete…");
  del.type = "button";
  del.onclick = async () => {
    if (confirm(`Delete "${t.name || when}"? Its ${t.tracks.length} tracks are gone for good.`)) await request(`${url}/delete`, { confirm: true });
  };
  const actions = el("div", "rec-actions controls");
  actions.append(download(`${url}/zip`, "Download all (ZIP)"), del);
  d.append(sum, actions, tracks);
  return d;
}

async function loadTakes() {
  try {
    const { takes } = await (await fetch("/api/record/takes")).json();
    const open = new Set([...document.querySelectorAll(".rec-take[open]")].map((d) => d.dataset.take));
    $("takes").replaceChildren(...takes.map(takeRow));
    for (const d of document.querySelectorAll(".rec-take")) d.open = open.has(d.dataset.take);
    if (!takes.length) $("takes").append(el("p", "set-doc", "No takes yet"));
  } catch {
    takesSeen = null;   // asked again with the next message
  }
}

// ------------------------------------------------------------------ wiring

$("rec").onclick = toggle;
$("all").onclick = () => snap && choose(snap.inputs.map((i) => i.index), true);
$("none").onclick = () => snap && choose(snap.inputs.map((i) => i.index), false);

const conn = (ok, text) => { $("conn").classList.toggle("ok", ok); $("conn").textContent = text; };
connectWs("/ws/record", {
  onOpen: () => { takesSeen = null; conn(true, "live"); },
  onClose: () => conn(false, "reconnecting…"),
  onMessage: (data) => {
    snap = JSON.parse(data);
    if (snap.takes !== takesSeen) { takesSeen = snap.takes; loadTakes(); }
    render();
  },
});

// The command palette (keys.js).
addCommands(() => [
  { title: snap?.recording ? "Stop recording…" : "Start recording", keys: ["r"], group: "Record",
    when: () => !$("rec").disabled, run: toggle },
  { title: "Record all inputs", group: "Record", when: () => !$("all").disabled, run: () => $("all").click() },
  { title: "Record no inputs", group: "Record", when: () => !$("none").disabled, run: () => $("none").click() },
]);
