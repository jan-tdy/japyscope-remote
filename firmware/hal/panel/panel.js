"use strict";

const KEYPAD = [["1", "2", "3"], ["4", "5", "6"], ["7", "8", "9"], ["FN2", "0", "BKSP"]];
const LABELS = { BKSP: "⌫", ENC_UP: "▲", ENC_DOWN: "▼", ENC_PUSH: "●", JOY_LEFT: "◀", JOY_RIGHT: "▶" };
const ENCODER = [[null, "ENC_UP", null], ["JOY_LEFT", "ENC_PUSH", "JOY_RIGHT"], [null, "ENC_DOWN", null]];
const KEYBOARD = {
  Enter: "ENC_PUSH", ArrowUp: "ENC_UP", ArrowDown: "ENC_DOWN", ArrowLeft: "JOY_LEFT",
  ArrowRight: "JOY_RIGHT", Backspace: "BKSP", f: "FN2", F: "FN2",
};
for (let digit = 0; digit <= 9; digit++) KEYBOARD[String(digit)] = String(digit);

const canvas = document.getElementById("screen");
const ctx = canvas.getContext("2d");
const status = document.getElementById("status");
const buttons = new Map();
const held = new Set();
let seq = null;
let sendChain = Promise.resolve();

function setStatus(text, isError) {
  status.textContent = text;
  status.classList.toggle("error", isError);
}

function sendKey(key, action) {
  sendChain = sendChain
    .then(() => fetch("/key", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key, action }),
    }))
    .then((response) => { if (!response.ok) throw new Error("HTTP " + response.status); })
    .catch((error) => setStatus("Key not sent: " + error.message, true));
}

function setHeld(key, isHeld) {
  if (held.has(key) === isHeld) return;
  if (isHeld) held.add(key); else held.delete(key);
  const button = buttons.get(key);
  if (button) button.classList.toggle("held", isHeld);
  sendKey(key, isHeld ? "down" : "up");
}

function addButton(parent, key) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = LABELS[key] || key;
  button.addEventListener("pointerdown", (event) => {
    button.setPointerCapture(event.pointerId);
    setHeld(key, true);
  });
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    button.addEventListener(type, () => setHeld(key, false));
  }
  buttons.set(key, button);
  parent.appendChild(button);
}

function buildControls() {
  for (const [parent, rows] of [[document.getElementById("keypad"), KEYPAD], [document.getElementById("encoder"), ENCODER]]) {
    for (const key of rows.flat()) {
      if (key === null) parent.appendChild(document.createElement("span"));
      else addButton(parent, key);
    }
  }
}

function drawFrame(frame) {
  const { width, height } = frame;
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  const bytes = Uint8Array.from(atob(frame.bitmap), (c) => c.charCodeAt(0));
  const stride = Math.ceil(width / 8);
  const image = ctx.createImageData(width, height);
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const white = (bytes[y * stride + (x >> 3)] >> (7 - (x & 7))) & 1;
      const value = white ? 255 : 0;
      const i = (y * width + x) * 4;
      image.data[i] = image.data[i + 1] = image.data[i + 2] = value;
      image.data[i + 3] = 255;
    }
  }
  ctx.putImageData(image, 0, 0);
}

async function refresh() {
  try {
    const response = await fetch("/screen" + (seq === null ? "" : "?since=" + seq), { cache: "no-store" });
    if (!response.ok) throw new Error("HTTP " + response.status);
    const frame = await response.json();
    if (!frame.unchanged) {
      drawFrame(frame);
      seq = frame.seq;
    }
    setStatus("Display " + (frame.profile || canvas.width + "×" + canvas.height), false);
  } catch (error) {
    setStatus("Controller not reachable: " + error.message, true);
  }
  setTimeout(refresh, 200);
}

window.addEventListener("keydown", (event) => {
  const key = KEYBOARD[event.key];
  if (!key || event.ctrlKey || event.metaKey || event.altKey) return;
  event.preventDefault();
  if (!event.repeat) setHeld(key, true);
});
window.addEventListener("keyup", (event) => {
  const key = KEYBOARD[event.key];
  if (key) setHeld(key, false);
});
window.addEventListener("blur", () => { for (const key of [...held]) setHeld(key, false); });

buildControls();
refresh();
