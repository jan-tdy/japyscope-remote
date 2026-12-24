"use strict";
// Loads the built simulator in headless Chromium, signs in to the Web UI with a code
// from the controller, and checks that both halves respond. Usage:
//   python simulator/build.py _site && node simulator/smoke.js _site
// Needs `playwright` (npm i playwright && npx playwright install chromium).
const http = require("http");
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright");

const root = path.resolve(process.argv[2] || "_site");
const TYPES = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".zip": "application/zip", ".py": "text/plain" };

function serve() {
  const server = http.createServer((req, res) => {
    const file = path.join(root, new URL(req.url, "http://x").pathname.replace(/^\/japyscope-remote\/simulator\//, "") || "index.html");
    if (!file.startsWith(root) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) { res.writeHead(404).end(); return; }
    res.writeHead(200, { "Content-Type": TYPES[path.extname(file)] || "application/octet-stream" }).end(fs.readFileSync(file));
  });
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(server)));
}

(async () => {
  const server = await serve();
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    await page.goto(`http://127.0.0.1:${server.address().port}/japyscope-remote/simulator/index.html`);
    await page.waitForSelector("#app:not([hidden])", { timeout: 240000 });
    const result = await page.evaluate(async () => {
      const api = window.japyscope;
      await api.ready;
      const first = api.screen().lines;
      await api.pressSequence(["ENC_DOWN", "ENC_DOWN", "ENC_DOWN", "ENC_PUSH", "ENC_PUSH"]);
      const code = (await api.waitForText("access code")).lines[1];
      const login = await api.request("GET", "/");
      const token = /name="csrf_token" value="([^"]+)"/.exec(login.text)[1];
      const signIn = await api.request("POST", "/", { body: `code=${code}&csrf_token=${token}`, contentType: "application/x-www-form-urlencoded" });
      const status = await api.request("GET", "/status");
      return { first, signIn: signIn.status, status: status.status, mount: status.text.includes("Mount Status") };
    });
    if (result.first[0] !== "In park position?" || result.signIn !== 302 || result.status !== 200 || !result.mount) {
      throw new Error("unexpected simulator state: " + JSON.stringify(result));
    }
    // The service worker must not push the Web UI iframe into quirks mode (#391).
    const webui = page.frames().find((frame) => frame.url().includes("/app/"));
    const mode = webui ? await webui.evaluate(() => document.compatMode) : "no iframe";
    if (mode !== "CSS1Compat") throw new Error("Web UI iframe is not in standards mode: " + mode);
    console.log("simulator smoke test passed");
  } finally {
    await browser.close();
    server.close();
  }
})().catch((error) => { console.error(error); process.exit(1); });
