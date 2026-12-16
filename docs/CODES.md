---
layout: default
title: On-device codes
permalink: /codes/
---

# DevTools codes, Key Map, etc.

## Key map (physical 3×4 keypad + KY-040 encoder + optional external joystick)

| Key | Meaning |
|---|---|
| 1 | Menu Up, "abc" in SmartSearch
| 3 | Force full refresh, "ghi" in SmartSearch |
| 2 | Jog Up, "def" in SmartSearch |
| 4 | Jog Left, "jkl" in SmartSearch |
| 6 | Jog Right, "pqrs" in SmartSearch |
| 8 | Jog Down, "wxyz" in SmartSearch |
| 7 | Menu Down, Jog speed, "tuv" in SmartSearch |
| 5 | OK, "mno" in SmartSearch |
| 9 | Back, "wxyz" in SmartSearch (a plain digit in Dev Tools) |
| 0 | digit "0" |
| FN2 | inside SmartSearch: cancel/back out |
| BKSP | delete last character in SmartSearch |
| Encoder rotate | scroll (menus, lists) |
| Encoder push | open / select / confirm |

### SmartSearch T9 exception

**Inside the SmartSearch/TYPE screen only**, this is flipped: "9" is a normal T9 letter key (classic-phone layout —
`w/x/y/z`), and **FN2** becomes "cancel out of SmartSearch" instead. 

## Full SmartSearch map

Each key's multi-tap cycle (repeated presses, in order) ends on its own digit, so catalog designations such as "M31" or "NGC 7000" can be typed without leaving the letter keys:

| Key | Cycle |
|---|---|
| 1 | a b c 1 |
| 2 | d e f 2 |
| 3 | g h i 3 |
| 4 | j k l 4 |
| 5 | m n o 5 |
| 6 | p q r s 6 |
| 7 | t u v 7 |
| 8 | w x y z 8 |
| 9 | w x y z 9 |
| 0 | 0, then a space on a quick repeat |

Going back from Search results ("9") to TYPE keeps the typed text so the query can be refined, but always starts the next keypress as a new character -- it never resumes a multi-tap cycle left over from before the search.

## Dev Tools codes

Type the four digits on the keypad: every key 0–9 is a literal digit here (so 9 is not Back and 3/5 are not refresh/OK), BKSP deletes the last digit and FN2 clears the entry. Without a keypad, rotate the encoder to pick a digit and push to lock it in.

| Code | Action | Notes |
|---|---|---|
| `0000` | Exit Dev Tools | back to where Dev Tools was opened from (normally the idle screen) |
| `0022` | Set repo | opens repo selection |
| `0033` | Set update channel | opens channel selection, Stable only / Stable + prereleases |
| `0044` | SSH | runs `systemctl enable --now ssh`, then shows the result plus IP/hostname and login user |
| `1001` | Enable more INDI drivers (camera, focuser, etc.) | **coming soon** |
| `1111` | Restart INDI server | |
| `1234` | Show system info | IP/hostname, uptime (`/proc/uptime`), INDI connection status  |
| `5000` | Launch Wi-Fi setup wizard | same flow as a factory-reset Wi-Fi join |
| `5001` | Switch Wi-Fi network |  picks between the Primary and Secondary Wi-Fi slots |
| `5555` | Select mount driver | opens driver selection (currently one option: Sky-Watcher Alt-Az GTi) |
| `9600` | Select communication interface | opens interface selection: RJ12 direct to mount, Bluetooth (SynScan), WiFi (SynScan), or SynScan/Stellarium app |
| `9601` | Re-pair Bluetooth mount | scans for nearby Bluetooth devices (~8s) and shows them on a pick list |
| `9955` | Run custom script | lists `.sh` scripts found in `{homepath}/custom` |
| `9956` | Run official script | lists and runs scripts published at [`github.com/japyscope/scripts`](https://github.com/japyscope/scripts) |


## Sudo password

- Default: a random 4-digit code generated per device on first boot
  (`shared.db`'s `init_db()`), stored as a salted PBKDF2 hash in
  `settings.sudo_password`. It used to be the hardcoded literal `1234` —
  the same password on every device, visible to anyone reading this repo
  — which is no longer the case (see jan-tdy/japyscope-remote#35).
- While still unchanged, the Menu entry itself reads "Sudo Password
  (default!)" every time the screen is opened, driven by
  `settings.sudo_password_is_default` reading `1` — a nag the owner can't
  miss by only seeing once, nudging them to pick their own.
- Set via Menu → Sudo Password (same 4-digit entry as Dev Tools codes — except 0000 is accepted as a password, and FN2 cancels, and no need to know the current code first) — this also clears the reminder and erases the generated code from `state`.
- Intended to guard destructive Dev Tools actions — none of the current codes need it (see table above), since none are destructive yet.
- **Not a real security boundary** — same spirit as the Web UI access code below: a deterrent, not encryption-grade auth. Don't build anything safety-critical behind it without upgrading the mechanism first.

## Web UI access code

- Dynamic, generated from the controller's Menu → Wi-Fi / Web Access screen, shown on the e-ink display with a countdown.
- Entered on the Web UI's login page (`/`) to gain access.
- Opening the Web UI's or Android app's login screen while logged out also wakes the display and shows/refreshes the code on its own (`webui/sysinfo.py` writes `wake_access_code` to the shared `state` table; `firmware/ui/controller.py`'s `tick()` picks it up), so walking over to the device and opening the menu by hand is optional. Rate-limited to once per 10 minutes total, regardless of how many clients ask, and deferred (never interrupting) if the device isn't on an idle screen.
- Opening the menu entry while a code is still valid just shows it again — it does not mint a new one, so glancing at the remaining time doesn't invalidate a code already shared or in use.
- To force a brand-new code before it expires (e.g. after sharing today's code), push the encoder while already on the WIFI_ACCESS screen ("push=new code"). This mints a fresh code, restarts the 10-minute countdown, and revokes the old code so it can no longer be used to log in. A browser session already logged in with the old code is unaffected — the code and the login session are independent.
- 5 wrong attempts → 30s lockout (see mockup `login-msg` flow, to be ported to `webui/routes/auth.py`).
- Deliberately not high-security — same LAN-only, deterrent-level design as the sudo password.

## Maintainer-facing status / error codes

| Code | Meaning | Where logged |
|---|---|---|
| `INDI-001` | indiserver failed to start (binary not found / bad driver name) | `japyscope-app` journal and painted directly to the e-ink panel |
| `INDI-002` | indiserver started but mount driver never reported CONNECTED | `japyscope-app` journal |
| `INDI-003` | indiserver crashed and was restarted by the watchdog | `japyscope-app` journal |
| `INDI-004` | Manual jog (keypad 2/4/6/8 or joystick, `ALIGN_JOG`/`TRACK`) failed — `IndiClient.jog()`'s `indi_setprop` calls (`TELESCOPE_SLEW_RATE`/`TELESCOPE_MOTION_NS`/`TELESCOPE_MOTION_WE`) couldn't reach the driver; a single missed nudge isn't worth leaving the jog screen over, so this is journal-only | `japyscope-app` journal |
| `OTA-001` | update check failed (no internet / GitHub API unreachable) | `japyscope-app` journal, Web UI → System |
| `OTA-002` | downloaded release failed checksum verification | same |
| `OTA-003` | new release failed its post-install health check, rolled back | same |
| `WIFI-001` | Joining a configured Wi-Fi network failed — either the initial AP-mode setup join (`/setup`) or configuring the secondary network (Web UI → System) | `japyscope-webui` journal, Web UI → Diagnostics |
| `SEARCH-001` | SmartSearch online lookup timed out / no internet — fell back to local catalogs only | `japyscope-app` journal |
| `SYS-001` | Daily `apt-get update`/`upgrade` step failed (best-effort — never blocks the JapyScope release step) | `japyscope-update` journal |
| `SYS-980` | A fatal OS/storage-level error (e.g. the SD card going read-only mid-run, confirmed during bring-up — see "Filesystem went read-only" in `docs/TROUBLESHOOTING.md`) crashed `japyscope-app` entirely | `japyscope-app` journal **and painted directly to the e-ink panel** (`firmware/main.py`'s `_show_fatal_error`) — this is one of the two codes that bypass the normal DB-backed UI, since it can fire exactly when the DB itself is unwritable, and the panel keeps showing it with no power if the Pi then crash-loops |
| `SYS-970` | Any other unhandled exception crashed `japyscope-app` (a bug, not a startup or OS/storage failure — those get their own codes above) — confirmed on hardware as a silent crash with nothing on the panel | `japyscope-app` journal (with full traceback) **and painted directly to the e-ink panel** — same `_show_fatal_error` mechanism as `SYS-980`, as a last resort so an unattended device never just goes blank |
| `SYS-990` | `systemctl poweroff` itself (requested via Menu → System → Power off, or the PARKED screen's "Power off") failed to run | Shown on the panel as "Power off failed"; the controller stays running and returns to IDLE. Detail in the `japyscope-app` journal |
| `SYS-991` | A Web UI System page action (restart controller, Wi-Fi setup, update, reboot, power off, restart INDI) failed to start, e.g. a missing sudoers grant | Flashed on the System page; detail in the `japyscope-webui` journal |

`install/update.py`'s `apply()` also writes live progress to `state`
(`update_status`/`update_phase`/`update_tag`/`update_error`), which
`firmware/ui/controller.py` polls (`_poll_update_status()`): a `checking`
/ `downloading` / `installing` screen appears on the device, but only by
taking over an already-idle screen — never by interrupting TRACK,
alignment, or anything else actually in progress, since the scheduled
daily check (`japyscope-update.timer`) fires at a random hour regardless
of what's on screen. Press `9`/push to hide it early (the update itself
keeps running either way). A finished update that restarted
`japyscope-app.service` (a real install, success or rolled-back failure)
shows its result once on the next boot, before `BOOT_PARK_CHECK`; one
that didn't (already up to date, or failed before anything was touched)
just returns the current process to `IDLE` on its own.
