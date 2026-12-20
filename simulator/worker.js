"use strict";

const PYODIDE_VERSION = "0.27.7";
importScripts(`https://cdn.jsdelivr.net/pyodide/v${PYODIDE_VERSION}/full/pyodide.js`);

const STEP_INTERVAL_MS = 50;
let pyodide = null;
let simulator = null;

function progress(text) {
  postMessage({ type: "progress", text });
}

async function boot({ prefix }) {
  progress("Loading Python…");
  pyodide = await loadPyodide();
  progress("Loading Pillow, SQLite, requests…");
  await pyodide.loadPackage(["Pillow", "requests", "markupsafe", "sqlite3", "tzdata"]);
  progress("Unpacking JapyScope Remote…");
  for (const [archive, dir] of [["app.zip", "/app"], ["vendor.zip", "/vendor"]]) {
    const response = await fetch(archive);
    if (!response.ok) throw new Error(`${archive}: HTTP ${response.status}`);
    pyodide.unpackArchive(await response.arrayBuffer(), "zip", { extractDir: dir });
  }
  progress("Starting the controller and Web UI…");
  const source = await (await fetch("bootstrap.py")).text();
  pyodide.FS.writeFile("/bootstrap.py", source);
  pyodide.runPython("import sys; sys.path.insert(0, '/'); from bootstrap import Simulator");
  simulator = pyodide.runPython("Simulator")(prefix);
  setInterval(step, STEP_INTERVAL_MS);
  postMessage({ type: "ready" });
}

let wasRunning = true;

function step() {
  const frame = simulator.step();
  if (frame) {
    const [seq, width, height, bitmap, lines, invertRow] = frame;
    postMessage({ type: "frame", seq, width, height, bitmap, lines, invertRow: invertRow ?? null });
  }
  const running = simulator.running;
  if (running !== wasRunning) {
    wasRunning = running;
    postMessage({ type: "running", running });
  }
}

function http({ id, method, path, contentType, body, headers }) {
  let reply;
  try {
    const [status, responseHeaders, data] = simulator.http(method, path, contentType || "", new Uint8Array(body), JSON.stringify(headers || {}));
    reply = { type: "http", id, status, headers: responseHeaders, body: data };
  } catch (error) {
    reply = { type: "http", id, status: 500, headers: [["Content-Type", "text/plain"]], body: new TextEncoder().encode(String(error)) };
  }
  postMessage(reply, [reply.body.buffer]);
}

onmessage = async (event) => {
  const message = event.data;
  try {
    if (message.type === "boot") await boot(message);
    else if (!simulator) return;
    else if (message.type === "key") simulator.key(message.key, message.action);
    else if (message.type === "http") http(message);
  } catch (error) {
    postMessage({ type: "error", text: String(error) });
  }
};
