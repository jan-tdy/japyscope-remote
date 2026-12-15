# Cutting a release

This is the process for publishing a version that devices in the field will
actually pick up via OTA (`install/update.py`, checked daily by the
`japyscope-update.timer` systemd timer, or on demand — see below).

## What `install/update.py` actually requires

Read this before changing the process — the updater (`install/update.py`)
is strict on purpose:

- The GitHub Release for the tag must contain **exactly one** application
  `*.tar.gz` asset (anything named `japyscope-venv-*.tar.gz` doesn't count
  towards this — see below). More or fewer application assets, and
  `apply()` refuses to install anything.
- That tarball must extract to a single top-level directory containing (at
  minimum) `firmware/main.py`, `webui/app.py`, `requirements.lock`, and
  `requirements-pyindi.lock` —
  i.e. it needs to be this repo's tracked tree at that tag, not some other
  subset of files.
- The asset needs a verifiable SHA-256: either GitHub's own asset `digest`
  (present automatically on most uploads) or a sidecar
  `<asset-name>.sha256` file (plain `sha256sum` output format) uploaded
  alongside it. The updater checks both.
- The tag name must match `[A-Za-z0-9][A-Za-z0-9._-]*` (anything sane like
  `v0.2.0` works; don't use spaces or slashes).
- `requirements.lock` must stay a valid `pip-compile --generate-hashes`
  lock file — `apply()` installs it with `pip install --require-hashes`,
  which fails outright on an unpinned or stale lock file.

The GitHub Action below (`.github/workflows/release.yml`) builds and
uploads an asset that satisfies all of this automatically from a `git
archive` of the tag — you shouldn't need to build the tarball by hand.

A second, independent workflow
(`.github/workflows/build-venv-trixie-armhf.yml`) attaches an optional
`japyscope-venv-trixie-armhf-<tag>.tar.gz` (+ `.sha256`) asset to the same
release: a precompiled venv for Trixie/armhf devices, so they can skip the
on-device `pip install` on a dependency bump — see docs/UPDATE.md. It runs
on the same tag push, independently of `release.yml`; a device the asset
doesn't match (wrong codename/arch, or missing because this workflow
hasn't finished or failed) just falls back to the on-device build, so a
release is still fully installable without it.

## Steps

1. **Land your changes on `main`** as normal.

2. **If `requirements.txt` changed**, regenerate the lock file before
   tagging (this repo doesn't do it automatically):
   ```
   pip install pip-tools
   pip-compile --generate-hashes --output-file=requirements.lock requirements.txt
   ```
   Commit the updated `requirements.lock`.

3. **Pick a version** (semver-ish is fine: `vMAJOR.MINOR.PATCH`, e.g.
   `v0.2.0`). There's no separate version file to bump — the tag itself
   *is* the version; `/opt/japyscope/current` is a symlink to
   `/opt/japyscope/releases/<tag>` on every device.

4. **Tag and push**:
   ```
   git tag v0.2.0
   git push origin v0.2.0
   ```

5. **The GitHub Action takes it from there**: on seeing the new tag, it
   builds `japyscope-remote-<tag>.tar.gz` via `git archive`, computes its
   SHA-256 into `<asset>.sha256`, and creates (or updates) the GitHub
   Release for that tag (as a draft, see step 6) with both files attached
   and auto-generated release notes. Check the *Actions* tab if you want to watch it run, and
   the repo's *Releases* page afterward to confirm exactly one `.tar.gz` +
   its `.sha256` are attached.

6. **Publish the draft once both workflows have finished.** The release
   stays a draft (invisible to `/releases/latest`, so no device sees it)
   until you publish it by hand. Wait for `release.yml` *and*
   `build-venv-trixie-armhf.yml` to go green first: a Trixie device that
   updates before the venv asset is attached falls back to the slow
   on-device build, which on a Pi Zero W is what ends in timeouts and
   `OTA-003` rollbacks. If the venv workflow failed, publishing anyway is
   fine; those devices just build on the device.

6. **Devices pick it up**:
   - Automatically, next time `japyscope-update.timer` fires (daily, plus
     up to 30 min random jitter, per `install/systemd/japyscope-update.timer`).
   - Immediately, by running on the device (or over SSH):
     ```
     sudo /opt/japyscope/current/.venv/bin/python /opt/japyscope/current/install/update.py apply
     ```
     (`check` instead of `apply` just reports whether a newer tag exists,
     without installing it.)
   - A failed health check after install automatically rolls the `current`
     symlink back to the previous release and restarts the services — see
     `docs/UPDATE.md` / `docs/TROUBLESHOOTING.md` for the `OTA-00x` error
     codes this can log.

## Android app

`release.yml` also builds the signed Android app for `vMAJOR.MINOR.PATCH`
tags (versionCode `MAJOR*1000000 + MINOR*1000 + PATCH`). It packs the app
into the release tarball as `android-app/japyscope.apk` plus
`android-app/version.json`, and attaches it to the Release as
`japyscope-remote-<tag>.apk`. Each device's Web UI serves it at
`/app/latest.apk`, and the app offers the update when it connects to a
device running a newer release. Without the signing secrets, or for any
other tag shape, the workflow logs a warning and publishes the device
release without the app.

One-time setup:

1. Create the release keystore once and keep it backed up. Every later
   APK must be signed with it, or installed apps refuse the update:
   ```
   keytool -genkeypair -v -keystore japyscope-release.jks -alias japyscope \
     -keyalg RSA -keysize 4096 -validity 10000
   ```
2. Add four repository secrets under *Settings → Secrets and variables →
   Actions*:
   - `ANDROID_KEYSTORE_BASE64` — the output of `base64 -w0 japyscope-release.jks`
   - `ANDROID_KEYSTORE_PASSWORD`
   - `ANDROID_KEY_ALIAS` (`japyscope` above)
   - `ANDROID_KEY_PASSWORD`
3. Uninstall any app installed before this setup (debug-signed or
   self-built), then install `japyscope-remote-<tag>.apk` once by hand.
   Android rejects an update signed with a different key. Later updates
   come through the app.

## If a release is missing its application asset

`gh release view <tag>` lists what's actually attached — if the GitHub
Release for a pushed tag has only a `japyscope-venv-*.tar.gz` (no plain
`japyscope-remote-<tag>.tar.gz`), `release.yml` never ran for that tag
(commonly a tag pushed with the wrong case, e.g. `V0.47.0` instead of
`v0.47.0` — the workflow's push trigger matches both `v*` and `V*`, but a
tag typed some other way, or pushed before this fix, can still slip
through). Backfill it without cutting a new tag:

```
gh workflow run release.yml -f tag=<the tag, exactly as it was pushed>
```

Devices running an `install/update.py` from before the precompiled-venv
feature (commit adding `VENV_ASSET_PREFIX`) don't know to ignore the
`japyscope-venv-*.tar.gz` asset — on a venv-only release they install it
as if it were the application tree and crash on its symlinks ("unsafe
archive member") instead of cleanly rejecting the release. On any current
`install/update.py` this fails safely instead ("release must contain
exactly one application .tar.gz asset"), but with no update installed
either way, so backfilling the missing asset is still the fix.

## If you ever need to build the release asset by hand

(The Action should make this unnecessary — this is a fallback.)

```
TAG=v0.2.0
git archive --format=tar.gz --prefix="japyscope-remote-${TAG}/" \
  -o "japyscope-remote-${TAG}.tar.gz" "$TAG"
sha256sum "japyscope-remote-${TAG}.tar.gz" > "japyscope-remote-${TAG}.tar.gz.sha256"
gh release create "$TAG" \
  "japyscope-remote-${TAG}.tar.gz" "japyscope-remote-${TAG}.tar.gz.sha256" \
  --title "$TAG" --generate-notes --draft
```
