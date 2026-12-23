// The EQ toolbar over the spectrum, as on TF StageMix's EQ screen (when the EQ can be edited):
// EQ and HPF on / off, undo / redo, and its menu: Gain flat, Copy, Paste, Compare (A/B with
// the copied EQ, or with the EQ before your changes). Every change goes through eqedit.js.

import { editable, editEq, eqShown, eqSnapshot, setEq } from "./eqedit.js";
import { canRedo, canUndo, collect, commit, eqBefore, onEqHistory, onEqUserEdit, redoEq, revert, undoEq } from "./eqhistory.js";
import { $, el, state } from "./shared.js";

const bar = $("eq-bar");
const CLIP_KEY = "tf.eqClip";   // the copied EQ, kept in this browser (it survives a reload)

function button(text, title, onclick) {
  const b = el("button", "eqb-btn", text);
  b.type = "button";
  b.title = title;
  b.onclick = onclick;
  return b;
}

const eqOn = button("EQ", "EQ on / off", () => editEq("EQ", { on: !state.eq.eq.on }));
const hpfOn = button("HPF", "High-pass filter on / off", () => editEq("HPF", { on: !state.eq.eq.hpf.on }));
const undo = button("↶", "Undo", () => { if (editable()) { endCompare(true); say(undoEq()); } });
const redo = button("↷", "Redo", () => { if (editable()) { endCompare(true); say(redoEq()); } });
undo.setAttribute("aria-label", "Undo");
redo.setAttribute("aria-label", "Redo");

// A/B: the EQ shown is swapped for another (written to the desk, so you hear it); pressed again
// it goes back, on what the comparison changed only. Any other change (a drag or typed value
// too) ends the comparison where it is: a step in the history, like any change.
let compare = null;   // {input, changes, label}
function startCompare(changes, label) {
  compare = { input: state.input, changes, label };
  syncEqBar();
}
function endCompare(restore = false) {
  if (!compare) return;
  const { input, changes } = compare;
  compare = null;
  if (restore) say(revert(changes).kept);
  else commit(input, changes);
  syncEqBar();
}
onEqUserEdit(() => endCompare());
const ab = button("A/B", "Compare: hear the other EQ; again to come back", () => {
  if (!editable()) return;
  if (compare) endCompare(true);
  else startCompare(collect(() => setEq(clip())), "copied");
});

function clip() {
  try { return JSON.parse(localStorage.getItem(CLIP_KEY)); } catch { return null; }
}

// The menu (a <details>, like View): less used, and a confirm for what replaces the EQ.
const menu = el("details", "eqb-menu");
const summary = el("summary", "eqb-btn", "⋯");
summary.title = "More";
summary.setAttribute("aria-label", "EQ menu");
const panel = el("div", "eqb-panel");
const items = {
  flat: button("Gain flat", "Every band's gain to 0 dB", () => {
    const eq = eqSnapshot();
    for (const b of eq.bands) if (b.type !== "hpf" && b.type !== "lpf") b.gain = 0;
    run(eq);
  }),
  copy: button("Copy", "Copy this EQ", () => {
    try { localStorage.setItem(CLIP_KEY, JSON.stringify({ ...eqSnapshot(), from: state.eq.source })); } catch { /* storage off */ }
    menu.open = false;
    syncEqBar();
  }),
  paste: button("Paste", "Replace this EQ with the copied one", () => {
    const c = clip();
    if (c && confirm(`Replace the EQ of ${state.eq.source} with the one copied from ${c.from || "another channel"}?`)) run(c);
  }),
  before: button("Compare with before", "Hear the EQ as it was before your changes; again to come back", () => {
    menu.open = false;
    if (!editable()) return;
    if (compare) endCompare(true);
    else startCompare(revert(eqBefore().changes).done, "before");
  }),
};
function run(eq) {
  endCompare();
  commit(state.input, collect(() => setEq(eq)));
  menu.open = false;
}
panel.append(...Object.values(items));
menu.append(summary, panel);
document.addEventListener("click", (e) => { if (menu.open && !menu.contains(e.target)) menu.open = false; });

// What going back left alone, said for a few seconds.
const note = el("span", "eqb-note");
note.setAttribute("role", "status");
let noteTimer = null;
function say(kept) {
  if (!kept.length) return;
  note.textContent = `Changed since, kept: ${kept.join(", ")}`;
  clearTimeout(noteTimer);
  noteTimer = setTimeout(() => { note.textContent = ""; }, 6000);
}

bar.append(eqOn, hpfOn, undo, redo, ab, menu, note);

// The toolbar's actions for the keyboard and the command palette (keys.js): each presses its
// button, so a shortcut does exactly what a tap does, and only while the button could be pressed.
export function eqCommands() {
  const cmd = (title, b, keys) => ({ title, keys, group: "EQ", when: () => !bar.hidden && !b.disabled && !b.hidden, run: () => b.click() });
  return [
    cmd("Undo", undo, ["mod+z"]),
    cmd("Redo", redo, ["mod+shift+z", "mod+y"]),
    cmd("EQ on / off", eqOn),
    cmd("HPF on / off", hpfOn),
    cmd("Compare (A/B)", ab),
    cmd("Gain flat", items.flat),
    cmd("Copy", items.copy),
    cmd("Paste", items.paste),
    cmd(items.before.textContent, items.before),
  ];
}

// Kept in step with the EQ shown (called each frame the plot is drawn; it only touches the DOM
// when something changed).
let shown = null;
export function syncEqBar() {
  const on = !!eqShown();
  if (compare && compare.input !== state.input) endCompare();
  const eq = on && state.eq.eq, c = on && clip();
  const b = on && eqBefore();
  const changed = !!b && b.changes.size > 0;   // nothing to hear when it's the same
  const key = on ? JSON.stringify([eq.on, eq.hpf && eq.hpf.on, canUndo(), canRedo(), !!c, !!compare, compare && compare.label, b && b.at, changed, state.input]) : "";
  if (key === shown) return;
  shown = key;
  bar.hidden = !on;
  if (!on) { menu.open = false; return; }
  eqOn.setAttribute("aria-pressed", String(eq.on));
  hpfOn.setAttribute("aria-pressed", String(!!(eq.hpf && eq.hpf.on)));
  hpfOn.hidden = !eq.hpf;
  undo.disabled = !canUndo();
  redo.disabled = !canRedo();
  ab.disabled = !compare && !c;
  ab.setAttribute("aria-pressed", String(!!compare));
  ab.title = compare ? `Hearing the ${compare.label} EQ: press to come back` : c ? `Compare with the EQ copied from ${c.from || "another channel"}` : "Copy an EQ first to compare with it";
  items.paste.disabled = !c;
  items.before.disabled = !compare && !changed;
  const at = b.at && new Date(b.at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  items.before.textContent = compare && compare.label === "before" ? "Back to your EQ" : at ? `Compare with before (${at})` : "Compare with before";
  items.before.title = at ? `Hear the EQ without your changes since ${at}; again to come back` : "Nothing changed here yet";
}
onEqHistory(syncEqBar);
