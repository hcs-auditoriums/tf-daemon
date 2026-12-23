// Who else is on the pages: a small count in the top bar ("2 others") while somebody is, and the
// panel it opens: their names and pages, this device's name to change, and the last changes
// anyone made. Loaded by keys.js, so it is on every page. The server's side, and what a device is: tf_daemon/people.py and activity.py.

import { $, el, loadItem, postJson, save } from "./common.js";
import { onPinDone, openPin, pinState, pinStateIs, pinTitle } from "./pin.js";

const EVERY_MS = 10000, OPEN_EVERY_MS = 2000;   // while the panel is open it follows closely

// ------------------------------------------------------------------ this device

const randomId = () => [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, "0")).join("");
const tab = randomId();   // this page, until it is closed or reloaded
let device = loadItem("tf.device", "");
if (!/^[0-9a-f]{32}$/.test(device)) { device = randomId(); save("tf.device", device); }
// A cookie, so that every request (and websocket) says which device it is from.
document.cookie = `tf_device=${device}; path=/; max-age=31536000; samesite=strict`;

function kind() {
  const ua = navigator.userAgent;
  if (/iPhone|iPod/.test(ua)) return "iPhone";
  if (/iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1)) return "iPad";   // an iPad says it is a Mac
  if (/Android/.test(ua)) return "Android";
  if (/CrOS/.test(ua)) return "Chromebook";
  if (/Windows/.test(ua)) return "Windows PC";
  if (/Macintosh/.test(ua)) return "Mac";
  return /Linux/.test(ua) ? "Linux PC" : "";
}

// ------------------------------------------------------------------ saying we are here

let now = { name: "", people: [], changes: [], sweep: null };   // the server's last answer
const listeners = [];
export function onPeople(fn) { listeners.push(fn); }   // each answer: {name, people, changes, sweep}
let timer = null, asked = 0;

// Tell the server this page is on screen; its answer is everything shown here.
export async function refreshPeople() {
  clearTimeout(timer);
  if (document.hidden) return;   // not on screen: not here. Coming back asks again (below).
  const n = ++asked;
  const got = await postJson("/api/people/here", { tab, path: location.pathname, kind: kind(), name: loadItem("tf.deviceName", "") });
  if (n !== asked) return;   // a later one is on its way
  if (got.people) {
    now = got;
    pinStateIs(got.pin);
    if (!loadItem("tf.deviceName", "")) save("tf.deviceName", got.name);
    render();
    for (const fn of listeners) fn(now);
  }
  clearTimeout(timer);
  timer = setTimeout(refreshPeople, panel ? OPEN_EVERY_MS : EVERY_MS);
}
function bye() {
  clearTimeout(timer);
  asked++;
  navigator.sendBeacon("/api/people/bye", new Blob([JSON.stringify({ tab })], { type: "application/json" }));
}
document.addEventListener("visibilitychange", () => (document.hidden ? bye() : refreshPeople()));
addEventListener("pagehide", bye);
addEventListener("pageshow", (e) => { if (e.persisted) refreshPeople(); });   // back to a page the browser kept

// ------------------------------------------------------------------ the count in the top bar

const button = el("button", "people-btn");
button.type = "button";
button.hidden = true;
button.append(el("span", "people-n"), el("span", "people-word"));
button.onclick = () => openPeople();
document.querySelector("header .status")?.insertBefore(button, $("conn"));

function render() {
  const others = now.people.filter((p) => !p.you);
  const word = others.length === 1 ? "other" : "others";
  button.hidden = !others.length;
  button.firstChild.textContent = others.length;
  button.lastChild.textContent = ` ${word}`;
  button.title = others.map((p) => p.name).join(", ");
  button.setAttribute("aria-label", `${others.length} ${word} connected`);
  if (panel) renderPanel();
}

// ------------------------------------------------------------------ the panel

let panel = null;   // {list, changes, pin} while it is open

export function openPeople() {
  if (panel) return;
  const from = document.activeElement;
  const back = el("div", "pal-back people-back");
  const box = el("div", "pal people");
  box.setAttribute("role", "dialog");
  box.setAttribute("aria-label", "Connected devices");
  const close = () => { back.remove(); panel = null; from?.focus?.(); };

  const head = el("div", "people-head");
  const x = el("button", "vp-x", "×");
  x.type = "button";
  x.setAttribute("aria-label", "Close");
  x.onclick = close;
  head.append(el("h2", "", "Connected"), x);

  const mine = el("label", "people-me", "This device ");
  const name = el("input");
  name.type = "text";
  name.maxLength = 24;
  name.value = now.name;
  name.setAttribute("autocomplete", "off");
  name.onchange = () => {
    if (name.value.trim()) save("tf.deviceName", name.value.trim());
    refreshPeople().then(() => { name.value = now.name; });
  };
  name.onkeydown = (e) => { if (e.key === "Enter") name.blur(); };
  mine.append(name);

  const body = el("div", "people-body");
  const list = el("ul", "people-list");
  const changes = el("ul", "people-list people-changes");
  body.append(mine, list, el("h3", "", "Changes"), changes);
  const pin = el("button", "people-pin");
  pin.type = "button";
  pin.onclick = openPin;
  body.append(pin);
  box.append(head, body);
  back.append(box);
  back.tabIndex = -1;
  back.addEventListener("pointerdown", (e) => { if (e.target === back) close(); });
  back.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.preventDefault(); close(); } });
  document.body.append(back);
  back.focus();
  panel = { list, changes, pin };
  renderPanel();
  refreshPeople();
}

export const who = (c) => (c.you ? "You" : c.name);
export const ago = (s) => (s < 60 ? `${s} s` : s < 3600 ? `${Math.floor(s / 60)} min` : `${Math.floor(s / 3600)} h`);

function row(...cells) {
  const li = el("li");
  li.append(...cells);
  return li;
}

function renderPanel() {
  panel.pin.hidden = !pinState().available;
  panel.pin.textContent = pinTitle();
  const others = now.people.filter((p) => !p.you);
  panel.list.replaceChildren(...others.map((p) => row(el("span", "people-name", p.name), el("span", "people-what", p.pages.join(", ")))));
  if (!others.length) panel.list.append(row(el("span", "people-what", "No other device")));
  panel.changes.replaceChildren(...now.changes.map((c) => row(el("span", "people-name", `${who(c)} · ${c.what}`), el("span", "people-what", ago(c.age_s)))));
  if (!now.changes.length) panel.changes.append(row(el("span", "people-what", "None since the server started")));
}

onPinDone(refreshPeople);
refreshPeople();
