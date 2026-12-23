// The history of this person's EQ changes: undo / redo, and "compare" (eqbar.js).
//
// Others change the same EQ (on the desk, on another page), so a step holds only the bands
// changed here, each before and after, never the whole EQ. Going back sets a band only while it
// is still as this person left it; one changed since, in any setting, is kept whole, and named
// (half of each would be an EQ nobody chose).

import { bandNow, edit, editable, rawFor, refreshPop } from "./eqedit.js";
import { state } from "./shared.js";

const UNDO_MAX = 50;
// A change is {key: band ("EQ", "HPF", "L", ...), from, to: its settings {type, freq, ...}}; a
// step or a comparison is a Map of them by key. Per input: the steps, and ``mine``: each band
// changed here, from before that to how it was last left here (since ``at``).
const inputs = new Map();
function hist(input = state.input) {
  if (!inputs.has(input)) inputs.set(input, { undo: [], redo: [], mine: new Map(), at: null });
  return inputs.get(input);
}
const raw = (c, band) => JSON.stringify(rawFor(c.key, band));   // as the desk holds it
const same = (c, a, b) => raw(c, a) === raw(c, b);
const swap = (c) => ({ ...c, from: c.to, to: c.from });

let onUserEdit = () => {}, onHistory = () => {};
export function onEqUserEdit(fn) { onUserEdit = fn; }
export function onEqHistory(fn) { onHistory = fn; }

let step = new Map();    // the change being made: a drag is one step, however many edits
let collecting = null;   // a change of many settings (collect)

// Every change a person makes (a drag, a typed value, a toolbar button) starts here.
export function beginStep() {
  if (collecting) return;
  onUserEdit();
  step = new Map();
}

function add(changes, c) {
  const had = changes.get(c.key);
  // Changed by someone else in between: "before" is how they left it, not how it was before mine.
  changes.set(c.key, had && same(c, had.to, c.from) ? { ...had, to: c.to } : c);
}

function push(input, changes) {
  const h = hist(input);
  h.undo.push(changes);
  if (h.undo.length > UNDO_MAX) h.undo.shift();
  h.redo = [];
}

function noteMine(input, changes) {
  const h = hist(input);
  h.at ??= Date.now();
  for (const c of changes) add(h.mine, c);
}

// eqedit.js: each band as it is changed.
export function record(input, c) {
  if (collecting) { add(collecting, c); return; }
  if (!step.size) {
    if (same(c, c.from, c.to)) return;   // nothing changed yet: no step
    push(input, step);
  }
  add(step, c);
  noteMine(input, [c]);
  onHistory();
}

// Run ``fn``, whose edits belong together, and return them; commit makes them one step.
export function collect(fn) {
  const out = collecting = new Map();
  try { fn(); } finally { collecting = null; }
  refreshPop();
  return out;
}
export function commit(input, changes) {
  const real = new Map([...changes].filter(([, c]) => !same(c, c.from, c.to)));
  if (!real.size) return;
  push(input, real);
  noteMine(input, real.values());
  onHistory();
}

// Put back what ``changes`` changed. Returns ``done`` (the way forward again: revert it to
// return) and ``kept``: the bands left alone because they changed since.
export function revert(changes) {
  const done = new Map(), kept = [];
  collect(() => {
    for (const [key, c] of changes) {
      const now = bandNow(key);
      if (same(c, now, c.to)) {
        const differs = Object.entries(c.from).filter(([name, v]) => v !== c.to[name]);
        if (differs.length) edit(key, Object.fromEntries(differs));
      } else if (!same(c, now, c.from)) { kept.push(key); continue; }
      done.set(key, swap(c));
    }
  });
  return { done, kept };
}

export const canUndo = () => hist().undo.length > 0;
export const canRedo = () => hist().redo.length > 0;
export const undoEq = () => go("undo", "redo");
export const redoEq = () => go("redo", "undo");
function go(from, to) {
  const h = hist();
  if (!h[from].length || !editable() || state.eqEditing) return [];
  const { done, kept } = revert(h[from].pop());
  if (done.size) { h[to].push(done); noteMine(state.input, done.values()); }
  onHistory();
  return kept;
}

// What "Compare with before" goes back on: the changes made here to this input that still
// stand, since ``at``. Whatever the undo limit drops; never someone else's work.
export function eqBefore() {
  const { mine, at } = hist();
  return { at, changes: new Map([...mine].filter(([, c]) => !same(c, c.from, c.to) && same(c, bandNow(c.key), c.to))) };
}
