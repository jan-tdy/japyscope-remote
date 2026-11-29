#!/usr/bin/env bash
set -euo pipefail

# Switches to an *already configured* Wi-Fi slot (see wifi-config.sh / the
# Web UI's System page) without needing the password again — this is what
# Dev Tools code 5001 (firmware/ui/controller.py) calls. Configuring the
# primary slot (the /setup AP-join flow) already connects to it
# immediately; secondary never does on its own (see wifi-config.sh), so
# this script is how it actually gets activated, as well as how either
# slot gets switched back to later.
#
# "primary" is whatever was configured before: the /setup flow (NetworkManager
# profile 'JapyScope client'), Raspberry Pi Imager, raspi-config, or by hand.
# Switching to it stops overriding with the secondary profile and re-enables
# 'JapyScope client' if it exists; any other primary network is left to
# NetworkManager's/wpa_supplicant's own fallback.

if [[ $EUID -ne 0 || $# -ne 1 || ( $1 != primary && $1 != secondary ) ]]; then
  echo "usage: sudo japyscope-wifi-switch primary|secondary" >&2
  exit 2
fi
slot=$1

backend_file=/etc/japyscope/network-backend
if [[ ! -r $backend_file ]]; then
  echo "JapyScope network backend is not configured; run install.sh first." >&2
  exit 1
fi
# shellcheck disable=SC1090
source "$backend_file"

con_name='JapyScope client'
other_con_name='JapyScope client 2'
if [[ $slot == secondary ]]; then
  con_name='JapyScope client 2'
  other_con_name='JapyScope client'
fi

if [[ ${JAPYSCOPE_NETWORK_BACKEND:-} == networkmanager ]]; then
  if [[ $slot == secondary ]]; then
    if ! nmcli -t -f NAME connection show | grep -Fxq "$con_name"; then
      echo "secondary is not configured yet — set it up in the Web UI first." >&2
      exit 1
    fi
    nmcli connection modify "$con_name" connection.autoconnect yes
    nmcli connection modify "$other_con_name" connection.autoconnect no >/dev/null 2>&1 || true
    nmcli connection up id "$con_name" ifname wlan0
    exit 0
  fi
  # primary: stop overriding with secondary and let NetworkManager fall back.
  nmcli connection modify "$other_con_name" connection.autoconnect no >/dev/null 2>&1 || true
  nmcli connection down id "$other_con_name" >/dev/null 2>&1 || true
  # Switching to secondary turned autoconnect off on the /setup flow's profile;
  # without restoring it wlan0 has no autoconnecting profile left.
  if nmcli -t -f NAME connection show | grep -Fxq "$con_name"; then
    nmcli connection modify "$con_name" connection.autoconnect yes
    nmcli connection up id "$con_name" ifname wlan0
  fi
  exit 0
fi
if [[ ${JAPYSCOPE_NETWORK_BACKEND:-} != wpa_supplicant ]]; then
  echo "unknown JapyScope network backend: ${JAPYSCOPE_NETWORK_BACKEND:-missing}" >&2
  exit 1
fi
fragment=/etc/wpa_supplicant/japyscope-$slot.conf
if [[ ! -r $fragment ]]; then
  echo "$slot is not configured yet — set it up in the Web UI first." >&2
  exit 1
fi
config_tmp=$(mktemp /etc/wpa_supplicant/.japyscope.XXXXXX)
trap 'rm -f "$config_tmp"' EXIT
{
  printf '%s\n' 'ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev' 'update_config=1'
  cat "$fragment"
} > "$config_tmp"
chown root:root "$config_tmp"
chmod 600 "$config_tmp"
mv "$config_tmp" /etc/wpa_supplicant/wpa_supplicant.conf
trap - EXIT
wpa_cli -i wlan0 reconfigure
