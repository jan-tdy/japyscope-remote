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
const loading = document.getElementById("loading");
const buttons = new Map();
const held = new Set();
const screenText = document.getElementById("screen-text");
let worker = null;
let currentScreen = null;
let frameWaiters = [];
let resolveReady;
const readyPromise = new Promise((resolve) => { resolveReady = resolve; });
const pendingHttp = new Map();
let nextHttpId = 1;
// Names this tab's Web UI under app/<pageId>/, so the service worker routes the iframe's
// requests to this tab and not to another simulator tab of the same site (#390).
const pageId = Array.from(crypto.getRandomValues(new Uint8Array(8)), (byte) => byte.toString(16).padStart(2, "0")).join("");

function fail(text) {
  loading.textContent = text;
  loading.classList.add("error");
  loading.hidden = false;
}

function setHeld(key, isHeld) {
  if (held.has(key) === isHeld) return;
  if (isHeld) held.add(key); else held.delete(key);
  const button = buttons.get(key);
  if (button) button.classList.toggle("held", isHeld);
  if (worker) worker.postMessage({ type: "key", key, action: isHeld ? "down" : "up" });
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

function showText(lines, invertRow) {
  screenText.textContent = lines.map((line, i) => (i === invertRow ? "> " : "  ") + line).join("\n");
  canvas.setAttribute("aria-label", "Controller display: " + lines.join(" | "));
}

function drawFrame({ width, height, bitmap }) {
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  const stride = Math.ceil(width / 8);
  const image = ctx.createImageData(width, height);
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const white = (bitmap[y * stride + (x >> 3)] >> (7 - (x & 7))) & 1;
      const i = (y * width + x) * 4;
      image.data[i] = image.data[i + 1] = image.data[i + 2] = white ? 255 : 0;
      image.data[i + 3] = 255;
    }
  }
  ctx.putImageData(image, 0, 0);
}

function startWorker(prefix) {
  worker = new Worker("worker.js");
  worker.onerror = (event) => fail("Simulator failed: " + event.message);
  worker.onmessage = (event) => {
    const message = event.data;
    if (message.type === "progress") loading.textContent = message.text;
    else if (message.type === "error") fail("Simulator failed: " + message.text);
    else if (message.type === "frame") {
      drawFrame(message);
      showText(message.lines, message.invertRow);
      currentScreen = {
        seq: message.seq, width: message.width, height: message.height,
        lines: message.lines, invertRow: message.invertRow, bitmap: message.bitmap,
      };
      const waiting = frameWaiters;
      frameWaiters = [];
      for (const notify of waiting) notify();
    }
    else if (message.type === "running") document.getElementById("powered-off").hidden = message.running;
    else if (message.type === "http") {
      const reply = pendingHttp.get(message.id);
      pendingHttp.delete(message.id);
      if (reply) reply({ status: message.status, headers: message.headers, body: message.body });
    } else if (message.type === "ready") {
      loading.hidden = true;
      document.getElementById("app").hidden = false;
      document.getElementById("webui").src = `app/${pageId}/`;
      resolveReady(api);
    }
  };
  worker.postMessage({ type: "boot", prefix });
}

function nextFrame(timeoutMs) {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, timeoutMs);
    frameWaiters.push(() => { clearTimeout(timer); resolve(); });
  });
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function publicScreen() {
  if (!currentScreen) return null;
  const { bitmap, ...rest } = currentScreen;
  return { ...rest, bitmap: btoa(String.fromCharCode(...bitmap)) };
}

// Programmatic control for scripts and AI agents (docs/SIMULATOR.md).
const api = {
  keys: [...KEYPAD.flat(), ...ENCODER.flat().filter(Boolean)],
  ready: readyPromise,
  screen: publicScreen,
  async press(key, { holdMs = 80 } = {}) {
    if (!buttons.has(key)) throw new Error("unknown key " + key);
    setHeld(key, true);
    await sleep(holdMs);
    setHeld(key, false);
    await nextFrame(300);
    return publicScreen();
  },
  async pressSequence(keys, options) {
    for (const key of keys) await api.press(key, options);
    return publicScreen();
  },
  async waitForText(text, timeoutMs = 5000) {
    const deadline = Date.now() + timeoutMs;
    while (!currentScreen || !currentScreen.lines.some((line) => line.includes(text))) {
      const left = deadline - Date.now();
      if (left <= 0) throw new Error("timed out waiting for " + JSON.stringify(text));
      await nextFrame(left);
    }
    return publicScreen();
  },
  // Direct Web UI request (same session as the iframe). `path` starts with "/", e.g. "/api/v1/status".
  request(method, path, { body = "", contentType = "", headers = {} } = {}) {
    return new Promise((resolve) => {
      const id = nextHttpId++;
      const data = new TextEncoder().encode(body);
      pendingHttp.set(id, (reply) => resolve({
        status: reply.status,
        headers: Object.fromEntries(reply.headers),
        text: new TextDecoder().decode(reply.body),
      }));
      worker.postMessage({ type: "http", id, method, path, contentType, body: data.buffer, headers }, [data.buffer]);
    });
  },
};
window.japyscope = api;

function forwardWebRequests() {
  navigator.serviceWorker.addEventListener("message", (event) => {
    const { method, path, contentType, body } = event.data;
    const port = event.ports[0];
    if (event.data.pageId !== pageId) {
      // Another simulator tab's request: say so at once instead of leaving it to time out.
      port.postMessage({ notMine: true });
      return;
    }
    const id = nextHttpId++;
    pendingHttp.set(id, (reply) => port.postMessage(reply, [reply.body.buffer]));
    worker.postMessage({ type: "http", id, method, path, contentType, body }, [body]);
  });
}

async function main() {
  if (!("serviceWorker" in navigator) || !window.Worker) {
    fail("This browser cannot run the simulator (service workers and web workers are required).");
    return;
  }
  buildControls();
  window.addEventListener("keydown", (event) => {
    const key = KEYBOARD[event.key];
    if (!key || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.target instanceof HTMLButtonElement && event.key === "Enter") return;
    event.preventDefault();
    if (!event.repeat) setHeld(key, true);
  });
  window.addEventListener("keyup", (event) => {
    const key = KEYBOARD[event.key];
    if (key) setHeld(key, false);
  });
  window.addEventListener("blur", () => { for (const key of [...held]) setHeld(key, false); });
  document.getElementById("restart").addEventListener("click", () => location.reload());

  loading.textContent = "Registering the Web UI bridge…";
  const registration = await navigator.serviceWorker.register("sw.js");
  await navigator.serviceWorker.ready;
  if (!navigator.serviceWorker.controller) await new Promise((resolve) => {
    navigator.serviceWorker.addEventListener("controllerchange", resolve, { once: true });
    setTimeout(resolve, 2000);
  });
  const prefix = new URL("app/" + pageId, registration.scope).pathname;
  startWorker(prefix);
  forwardWebRequests();
}

main().catch((error) => fail("Simulator failed: " + error.message));
