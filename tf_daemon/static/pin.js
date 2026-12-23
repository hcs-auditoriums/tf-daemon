// The optional PIN (tf_daemon/pin.py): with one set, a change from a device that hasn't entered it
// is refused (401), and the refusal opens the dialog here, whatever page or script asked. The
// change isn't sent again by itself: by the time the PIN is typed the desk may have moved on.

import { el } from "./common.js";

let state = { available: false, set: false, unlocked: true };
let onDone = () => {};
export const pinState = () => state;
export function pinStateIs(s) { state = s; }                 // from the server (people.js)
export function onPinDone(fn) { onDone = fn; }               // entered, set or removed

const plainFetch = window.fetch.bind(window);
window.fetch = async (...args) => {
  const r = await plainFetch(...args);
  if (r.status === 401) r.clone().json().then((d) => { if (d.pin) enterPin(); }, () => {});
  return r;
};

async function send(method, path, pin) {
  try {
    const r = await plainFetch(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify({ pin }) });
    return await r.json();
  } catch { return { ok: false, error: "server unreachable" }; }
}

let shown = null;

// {title, note, type, buttons: [[label, pin => reply promise, needsPin]], done}
function dialog({ title, note, type, buttons, done }) {
  if (shown) return;
  const from = document.activeElement;
  const back = shown = el("div", "pal-back pin-back");
  const box = el("form", "pal pin");
  box.setAttribute("role", "dialog");
  box.setAttribute("aria-label", title);
  const input = el("input");
  input.type = type;
  input.inputMode = "numeric";
  input.maxLength = 12;
  input.setAttribute("autocomplete", "off");
  input.setAttribute("aria-label", "PIN");
  const error = el("p", "error");
  error.setAttribute("role", "alert");
  const close = () => { back.remove(); shown = null; from?.focus?.(); };
  const row = el("div", "pin-row");
  const press = async (act, needsPin) => {
    if (needsPin && !/^[0-9]{4,12}$/.test(input.value)) { error.textContent = "4 to 12 digits"; input.focus(); return; }
    for (const b of row.children) b.disabled = true;
    const d = await act(input.value);
    for (const b of row.children) b.disabled = false;
    if (!d.ok) { error.textContent = d.error || "Not done"; input.value = ""; input.focus(); return; }
    onDone();
    if (!done) { close(); return; }
    const ok = el("button", "primary", "OK");
    ok.type = "button";
    ok.onclick = close;
    row.replaceChildren(ok);
    box.replaceChildren(el("h2", "", done), row);
    ok.focus();
  };
  const cancel = el("button", "", "Cancel");
  cancel.type = "button";
  cancel.onclick = close;
  row.append(...buttons.map(([label, act, needsPin], i) => {
    const b = el("button", i ? "" : "primary", label);
    b.type = i ? "button" : "submit";
    if (i) b.onclick = () => press(act, needsPin);
    return b;
  }), cancel);
  box.onsubmit = (e) => { e.preventDefault(); press(buttons[0][1], buttons[0][2]); };
  box.append(el("h2", "", title), el("p", "people-what", note), input, error, row);
  back.append(box);
  back.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.preventDefault(); close(); } });   // and on: Esc also cancels a ring-out
  document.body.append(back);
  input.focus();
}

export function enterPin() {
  dialog({
    title: "Enter the PIN", note: "Changes need it, once on this device.", type: "password", done: "Unlocked. Make your change again.",
    buttons: [["Unlock", (pin) => send("POST", "/api/pin/unlock", pin), true]],
  });
}

function setPin() {
  const save = ["Save", (pin) => send("PUT", "/api/pin", pin), true];
  dialog({
    title: state.set ? "Change the PIN" : "Set a PIN", type: "text",
    note: "4 to 12 digits. Everyone can still look; to change anything, each device enters it once.",
    buttons: state.set ? [save, ["Remove PIN", () => send("PUT", "/api/pin", ""), false]] : [save],
  });
}

// What this device can do about the PIN, for the panel's button and the command palette.
export const pinTitle = () => (!state.set ? "Set a PIN…" : state.unlocked ? "Change PIN…" : "Enter PIN…");
export const openPin = () => (state.set && !state.unlocked ? enterPin() : setPin());
