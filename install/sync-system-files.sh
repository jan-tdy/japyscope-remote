#!/usr/bin/env bash
set -euo pipefail

# Keeps /usr/local/sbin/japyscope-*, /etc/sudoers.d/japyscope and the
# systemd unit files in sync with whatever release is actually installed.
# install.sh calls this during a full install; install/update.py calls it
# after every OTA update too -- an OTA update only extracts the new code
# under /opt/japyscope/releases/<tag> and flips the `current` symlink, so
# without this step these OS-level files would silently keep running
# whatever a past install.sh run happened to leave behind, however much a
# newer release's install/*.sh, the sudoers line, or a systemd unit
# changes. (This is what a real "usage: sudo japyscope-wifi SSID"
# WIFI-001 failure on an OTA-updated device turned out to be:
# /usr/local/sbin/japyscope-wifi was still the pre-secondary-Wi-Fi
# version, since no install.sh run had touched it since the device's
# original install.)

if [[ $EUID -ne 0 ]]; then
  echo "run this as root (install.sh and update.py both already do)" >&2
  exit 1
fi

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source_dir=$(cd -- "$script_dir/.." && pwd)

install -o root -g root -m 755 "$source_dir/install/wifi-config.sh" /usr/local/sbin/japyscope-wifi
install -o root -g root -m 755 "$source_dir/install/wifi-ap.sh" /usr/local/sbin/japyscope-wifi-ap
install -o root -g root -m 755 "$source_dir/install/wifi-switch.sh" /usr/local/sbin/japyscope-wifi-switch
install -o root -g root -m 755 "$source_dir/install/bluetooth-mount.sh" /usr/local/sbin/japyscope-bluetooth-mount
install -o root -g root -m 755 "$source_dir/install/official-script-runner.sh" /usr/local/sbin/japyscope-run-official-script

# Validated under a name sudo ignores (it skips files with a dot) and moved
# into place only if valid: a broken sudoers file would lock out sudo system-wide.
sudoers_tmp=$(mktemp /etc/sudoers.d/.japyscope.XXXXXX)
trap 'rm -f "$sudoers_tmp"' EXIT
printf '%s\n' 'japyscope ALL=(root) NOPASSWD: /usr/local/sbin/japyscope-wifi *, /usr/local/sbin/japyscope-wifi-ap --force, /usr/local/sbin/japyscope-wifi-switch *, /usr/local/sbin/japyscope-bluetooth-mount *, /usr/local/sbin/japyscope-run-official-script *, /bin/systemctl restart japyscope-app.service, /bin/systemctl start japyscope-update.service, /bin/systemctl start japyscope-update-now.service, /bin/systemctl reboot, /bin/systemctl poweroff, /bin/systemctl enable --now ssh, /bin/journalctl *, /usr/bin/journalctl *' > "$sudoers_tmp"
chmod 440 "$sudoers_tmp"
visudo -cf "$sudoers_tmp"
mv "$sudoers_tmp" /etc/sudoers.d/japyscope
trap - EXIT

timer_changed=0
cmp -s "$source_dir/install/systemd/japyscope-update.timer" /etc/systemd/system/japyscope-update.timer || timer_changed=1
new_units=()
for unit_file in "$source_dir"/install/systemd/*; do
  # Only units this device has never had: an existing one may have been disabled on purpose (install.sh --no-ap).
  if [[ ! -e /etc/systemd/system/$(basename "$unit_file") ]] && grep -q '^\[Install\]' "$unit_file"; then
    new_units+=("$(basename "$unit_file")")
  fi
done
install -o root -g root -m 644 "$source_dir"/install/systemd/* /etc/systemd/system/
if [[ -d /run/systemd/system ]]; then
  systemctl daemon-reload
  # A running timer keeps its old schedule until restarted; try-restart leaves a disabled one alone.
  if [[ $timer_changed -eq 1 ]]; then systemctl try-restart japyscope-update.timer; fi
  for unit in "${new_units[@]}"; do
    systemctl enable --now "$unit" || echo "sync-system-files: could not enable $unit" >&2
  done
fi

# Advertises the webui over mDNS/DNS-SD so the Android app (android/) can
# find this device by browsing instead of needing an exact hostname.
# avahi-daemon watches this directory and reloads on changes by itself.
# This script intentionally never runs apt (OTA updates call it with a tight
# timeout and no network retries), so on a device whose avahi-daemon
# predates this feature, don't silently drop mDNS discovery: say so.
if [[ -d /etc/avahi/services ]]; then
  install -o root -g root -m 644 "$source_dir/install/avahi-japyscope.service" /etc/avahi/services/japyscope.service
else
  echo "sync-system-files: /etc/avahi/services missing (avahi-daemon not installed) -- skipping mDNS service file; run 'apt-get install avahi-daemon' and re-run this script to enable Android app discovery" >&2
fi
