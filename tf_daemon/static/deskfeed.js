// The Mix and Desk pages' connection: one websocket (WS /ws/tf5, console/feed.py) that pushes the
// desk's data whenever it changes, so nothing is polled, and every write to the desk (deskWrite).
//
// The same rule as the audio page's (audio/live.js): a page that lost its connection shows old
// values, so until the desk's fresh data arrives its controls take no input and nothing is sent.
// The server says something at least every 2 s; silence means a dead socket (a phone that slept).

import { $, connectWs } from "./common.js";

const STALE_MS = 5000;
const listeners = new Set();   // called with each message of desk data
let sock = null, options = null;
let live = false, heardAt = 0;   // wall clock: a page's own clock may stop while the device sleeps
let link = new AbortController();

const main = document.querySelector("main");
const fresh = () => Math.abs(Date.now() - heardAt) < STALE_MS;

// ``areas``: what the page shows; ``onMessage(d)`` gets each; ``onState(up)``: connected or not.
export function startDeskFeed(opts) { options = opts; main.inert = true; connect(); }

function connect() {
  sock = connectWs("/ws/tf5", {
    onOpen: () => { heardAt = Date.now(); options.onState(true); sock.send({ areas: options.areas }); },
    onClose: lost,
    onMessage: (raw) => {
      if (!fresh()) { reconnect(); return; }   // after a silence: maybe a sleeping phone's backlog
      heardAt = Date.now();
      const d = JSON.parse(raw);
      if (d.type === "alive") return;
      if (d.type !== "status" && !d.error) { live = true; main.inert = false; }
      options.onMessage(d);
      for (const fn of listeners) fn(d);
    },
  });
}

function lost() {
  live = false;
  main.inert = true;
  link.abort();   // a request stuck on a dead network must not reach the desk later
  link = new AbortController();
  options.onState(false);
}

// A new connection now: closing a dead one could take a minute to finish.
function reconnect() {
  const old = sock.ws;
  old.onopen = old.onclose = old.onerror = old.onmessage = null;
  old.close();
  lost();
  connect();
}
const checkLink = () => { if (sock?.isOpen() && !fresh()) reconnect(); };
setInterval(checkLink, 1000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) checkLink(); });

// Call ``fn`` on every desk change while ``alive()`` holds (an editor's panel is still its own).
export function onDeskChange(fn, alive) {
  const wrapped = (d) => { if (alive()) fn(d); else listeners.delete(wrapped); };
  listeners.add(wrapped);
}

// Change the desk (a person's action: "confirm"). Always answers {ok, error?, ...}.
export async function deskWrite(path, body, method = "PUT") {
  if (!live || !fresh()) return { ok: false, error: "reconnecting, nothing was sent" };
  const { signal } = link;
  try {
    const r = await fetch(path, {
      method, headers: { "Content-Type": "application/json" }, signal, body: JSON.stringify({ ...body, confirm: true }),
    });
    return await r.json();
  } catch {
    return { ok: false, error: signal.aborted ? "connection lost, check the desk" : "server unreachable" };
  }
}
