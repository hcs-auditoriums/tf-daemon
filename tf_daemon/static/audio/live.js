// Whether what this page shows of the desk is current, and every write that depends on it.
//
// Several people run the desk at once, so a page that has lost /ws/audio shows old values: a
// nudge of its fader would set the desk from where it was, not from where it is. From the
// connection's end until the desk's fresh state arrives, the desk controls are dimmed and take
// no input, a drag is dropped, and no write goes out (deskPut), waiting ones included.
//
// A phone that slept can keep a socket that looks open but is dead. The server says something
// at least every 2 s, audio running or not (the rings: audio/module.py), so silence means that:
// socket.js then connects again.

import { $ } from "./shared.js";

const STALE_MS = 5000;
const PANELS = ["console-panel", "strip-panel"];   // desk controls (the EQ's: eq-bar, the plot)

let desk = false, eq = false;    // the desk's state / the shown input's EQ came on this connection
let heardAt = 0;                 // wall clock: a page's own clock may stop while the device sleeps
let link = new AbortController();
const onLost = [], onLive = [];

export const linkFresh = () => Math.abs(Date.now() - heardAt) < STALE_MS;
export const deskLive = () => desk && linkFresh();
export const eqLive = () => eq && deskLive();
export const deskSignal = () => link.signal;     // aborts a request when the connection ends
export function onDeskLost(fn) { onLost.push(fn); }
export function onDeskLive(fn) { onLive.push(fn); }

// socket.js: something arrived. False after a silence: what comes now may be a sleeping phone's
// backlog, so connect again rather than trust it.
export function heard() {
  const fresh = linkFresh();
  heardAt = Date.now();
  return fresh;
}
export function linkOpened() { heardAt = Date.now(); }

export function deskLost() {
  desk = eq = false;
  link.abort();   // a request stuck on a dead network must not reach the desk later
  link = new AbortController();
  for (const id of [...PANELS, "eq-bar"]) $(id).inert = true;
  for (const fn of onLost) fn();
}
export function deskArrived() {
  if (desk) return;
  desk = true;
  for (const id of PANELS) $(id).inert = false;
  for (const fn of onLive) fn();
}
export function eqArrived() { eq = true; $("eq-bar").inert = false; }

// Change the desk (a person's action: "confirm"). ``dropped``: not sent, or cut off, because the
// connection was lost; nothing to report, the page already says it is reconnecting.
export async function deskPut(path, body) {
  if (!deskLive()) return { ok: false, dropped: true };
  const { signal } = link;
  try {
    const r = await fetch(path, {
      method: "PUT", headers: { "Content-Type": "application/json" }, signal, body: JSON.stringify({ ...body, confirm: true }),
    });
    return await r.json();
  } catch {
    return signal.aborted ? { ok: false, dropped: true } : { ok: false, error: "server unreachable" };
  }
}

// An open dialog stops the page, messages too: its time isn't silence.
for (const name of ["alert", "confirm", "prompt"]) {
  const show = window[name].bind(window);
  window[name] = (...args) => {
    const t = Date.now();
    try { return show(...args); } finally { heardAt += Date.now() - t; }
  };
}
