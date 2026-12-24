---
layout: default
title: Simulator
permalink: /simulator-docs/
---

# Simulator

The simulator runs the real controller UI and Web UI against a simulated mount (no INDI, GPIO or SPI). It comes in two forms, and both can be driven by scripts and AI agents.

## In the browser (GitHub Pages)

`https://jan-tdy.github.io/japyscope-remote/simulator/` runs everything client-side with Pyodide: the controller, the Web UI (in an iframe, served through a service worker) and one shared SQLite database. Nothing is sent anywhere and a reload resets all state. To sign in to the Web UI, open Menu → Wi-Fi / Web Access on the simulated controller and enter the six-digit code.

It is part of the docs site: `.github/workflows/simulator-pages.yml` builds `docs/` with Jekyll, adds the simulator (`python simulator/build.py <dir>`) under `/simulator/` and deploys on every push to `main` that touches the docs or the app code. Pull requests build everything and run `simulator/smoke.js` (headless Chromium) without publishing.

Limits: the mount is `SimulatedIndiClient` (no real motion), there are no processes, Wi-Fi, journald or Visual Astro network access, and the Web UI session is one cookie jar inside the page.

### Script or agent control

The page exposes `window.japyscope` (open the page with Playwright, Puppeteer or any browser tool that can run JavaScript):

| Call | Result |
| --- | --- |
| `await japyscope.ready` | resolves once the controller runs |
| `japyscope.screen()` | `{seq, width, height, lines, invertRow, bitmap}`: the display text, the selected row if the theme inverts it, and the 1bpp bitmap as base64 |
| `await japyscope.press(key, {holdMs})` | press and release one key, resolves with the new screen |
| `await japyscope.pressSequence([keys])` | several presses in order |
| `await japyscope.waitForText(text, timeoutMs)` | resolves when a display line contains `text` |
| `await japyscope.request(method, path, {body, contentType, headers})` | direct Web UI request (same session as the iframe): `{status, headers, text}` |

Keys: `0`-`9`, `FN2`, `BKSP`, `ENC_UP`, `ENC_DOWN`, `ENC_PUSH`, `JOY_LEFT`, `JOY_RIGHT` (`japyscope.keys`). The display text is also in the page as `#screen-text`. JSON API calls under `/api/v1/` need the header `X-Japyscope-App: android` on POST.

```js
const { chromium } = require("playwright");
const page = await (await chromium.launch()).newPage();
await page.goto("https://jan-tdy.github.io/japyscope-remote/simulator/");
const lines = await page.evaluate(async () => {
  await japyscope.ready;
  return (await japyscope.press("ENC_DOWN")).lines;
});
```

`simulator/smoke.js` is a complete example (sign-in included).

## On a machine (terminal or local HTTP)

```sh
python -m firmware.main --simulate                       # terminal display, keyboard input
python -m firmware.main --simulate --panel-port 8765     # browser panel on http://127.0.0.1:8765/
```

With `--panel-port`, agents and scripts can use the same panel over HTTP:

```sh
curl -s localhost:8765/screen          # {"seq", "width", "height", "lines", "invert_row", "bitmap"}
curl -s localhost:8765/screen?since=7  # {"seq": 7, "unchanged": true} when nothing changed
curl -s -X POST localhost:8765/key -H 'Content-Type: application/json' -d '{"key":"ENC_PUSH","action":"down"}'
curl -s -X POST localhost:8765/key -H 'Content-Type: application/json' -d '{"key":"ENC_PUSH","action":"up"}'
```

`lines` is the display text (empty for a bitmap frame such as the boot logo). The panel has no login: it listens on loopback only unless `--panel-host` says otherwise, and rejects cross-origin requests. Run the Web UI next to it with `python -m webui.app --db <same db> --port 8080`.
