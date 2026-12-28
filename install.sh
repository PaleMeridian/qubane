#!/usr/bin/env bash
# Installs Qubane in the Linux you run this in. Run it as your normal user, from this folder: bash install.sh
# On Windows you normally don't need it: install.ps1 brings a Linux of its own, in which this has already run.
# Run it again to update. Remove it with: bash uninstall.sh
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
say() { printf '%s\n' "$*"; }
stop() { printf '\nNot installed. %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1 || [ -x "/usr/sbin/$1" ] || [ -x "/sbin/$1" ]; }

[ "$(id -u)" -ne 0 ] || stop "Run this as your normal user, not as root."
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null || stop "Python 3.11 or newer is needed."
for cmd in docker sudo mkfs.ext4 mount umount; do have "$cmd" || stop "'$cmd' is missing."; done

OLD="$(python3 -c 'import json; print(json.load(open("/etc/qubane.json"))["data"])' 2>/dev/null || true)"
DATA="$(readlink -m "${QUBANE_DATA:-${OLD:-$HOME/qubane}}")"
[ -z "$OLD" ] || [ "$OLD" = "$DATA" ] || stop "Qubane is already installed and keeps its chats in $OLD. Remove it first with: bash uninstall.sh"
case "$DATA" in *[,\"\'\\\$\`]*) stop "The folder $DATA has a character Qubane can't use." ;; esac
if [ -e "$DATA" ] && [ ! -e "$DATA/qubane.db" ] &&
   [ -n "$(ls -A "$DATA" | grep -vxE 'settings\.json|models\.json|chatgpt\.json|grok\.json|claude-code|antigravity|extra-packages\.txt|archive|chats|locks|skills|themes|web-key|qubane\.(log|db).*' || true)" ]; then
  stop "Qubane keeps its chats in $DATA, but that folder already has other files in it.
Rename it, or choose another place: QUBANE_DATA=~/qubane-data bash install.sh"
fi

say "This will:"
say "  - copy the program to /usr/local/lib/qubane and add the command 'qubane'"
say "  - add a small helper that runs as root, for disks, folder sharing and the network block"
say "  - let your user run that one helper without a password (/etc/sudoers.d/qubane)"
have nft || say "  - install the package 'nftables', which the network block needs"
say "  - keep all chats in $DATA"
say "  - later, when you start it: download the programs for your chats (about 600 MB), and the browser when a chat first uses it (about 1.4 GB)"
say ""
if [ -e "$DATA/locks/web" ] && ! flock -n "$DATA/locks/web" true; then
  PID="$(cat "$DATA/locks/web")"
  stop "Qubane is running. Choose Quit at its icon, or press Ctrl+C in its window, then run this again.${PID:+ If it has neither, end it with: kill $PID}"
fi
sudo -v || stop "sudo is needed."

if [ -z "${QUBANE_DISTRO:-}" ]; then  # while its own distro is built, no Docker runs yet
if [ -e /usr/local/bin/qubane-update ]; then  # in its own distro, which may have started just now, Docker comes up by itself
  for _ in $(seq 60); do docker info >/dev/null 2>&1 && break; sleep 1; done
fi
if ! docker info >/dev/null 2>&1; then
  if sudo docker info >/dev/null 2>&1; then
    stop "Docker works, but only with sudo. Allow your user to use it, then try again in this same window:

    sudo usermod -aG docker $(id -un)
    newgrp docker
    bash install.sh

Anyone in the docker group can control this whole Linux without a password.
If a new window still can't use Docker later, log out and in again. In WSL, run \"wsl --shutdown\" in Windows
instead, which stops everything else in WSL as well."
  fi
  stop "Docker isn't running. Start it with: sudo service docker start"
fi
case "$(docker info --format '{{.OperatingSystem}}')" in *"Docker Desktop"*) stop "This needs Docker Engine in this Linux, not Docker Desktop." ;; esac
fi
if ! have nft; then
  have apt-get || stop "'nft' is missing. Install the package nftables, then try again."
  sudo apt-get install -y nftables || { sudo apt-get update && sudo apt-get install -y nftables; } || stop "'nftables' could not be installed."
fi

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
python3 - "$DATA" > "$TMP/conf" <<'PY'
import json, os, sys
print(json.dumps({"uid": os.getuid(), "gid": os.getgid(), "data": sys.argv[1]}))
PY
printf '%s ALL=(root) NOPASSWD: /usr/local/libexec/qubane-helper\n' "$(id -un)" > "$TMP/sudoers"
if have visudo; then sudo visudo -cqf "$TMP/sudoers" >/dev/null || stop "The sudo rule was not accepted."; fi

sudo rm -rf /usr/local/lib/qubane
sudo install -d -m 755 /usr/local/libexec /usr/local/lib/qubane/qubane/web/themes /usr/local/lib/qubane/image/claude /usr/local/lib/qubane/image/antigravity
sudo install -m 644 qubane/*.py /usr/local/lib/qubane/qubane/
sudo install -m 644 qubane/web/*.* /usr/local/lib/qubane/qubane/web/
sudo install -m 644 qubane/web/themes/*.css /usr/local/lib/qubane/qubane/web/themes/
sudo cp -r qubane/web/vendor /usr/local/lib/qubane/qubane/web/
sudo chown -R root:root /usr/local/lib/qubane/qubane/web/vendor && sudo chmod -R u=rwX,go=rX /usr/local/lib/qubane/qubane/web/vendor
sudo install -m 644 image/Dockerfile image/packages.txt image/browser.Dockerfile image/get-camoucat.py /usr/local/lib/qubane/image/
sudo install -m 644 image/claude/Dockerfile image/claude/sessions.py /usr/local/lib/qubane/image/claude/
sudo install -m 755 image/claude/open-page /usr/local/lib/qubane/image/claude/
sudo install -m 644 image/antigravity/Dockerfile image/antigravity/tools.py /usr/local/lib/qubane/image/antigravity/
sudo install -m 755 image/antigravity/get-agy /usr/local/lib/qubane/image/antigravity/
sudo install -m 644 seccomp.json tray.ps1 /usr/local/lib/qubane/
sudo install -m 755 qubane-helper /usr/local/libexec/qubane-helper
sudo install -m 644 "$TMP/conf" /etc/qubane.json
sudo install -m 440 "$TMP/sudoers" /etc/sudoers.d/qubane
printf '#!/bin/sh\nPYTHONPATH=/usr/local/lib/qubane PYTHONDONTWRITEBYTECODE=1 QUBANE_DATA="%s" exec python3 -P -m qubane "$@"\n' "$DATA" > "$TMP/qubane"
sudo install -m 755 "$TMP/qubane" /usr/local/bin/qubane
if [ -n "${QUBANE_DISTRO:-}" ] || [ -e /usr/local/bin/qubane-update ]; then  # its own Linux
  sudo install -m 755 distro/update.sh /usr/local/bin/qubane-update
  sudo install -m 644 distro/qubane-net.service /etc/systemd/system/qubane-net.service
  sudo install -D -m 644 distro/docker.conf /etc/systemd/system/docker.service.d/qubane.conf
fi

# On a Linux desktop, it's in the menu too. Without the icon in the panel, it starts there all the same.
if [[ "$(uname -r)" != *[Mm]icrosoft* ]] && [ -z "${QUBANE_DISTRO:-}" ] && { [ -n "${XDG_CURRENT_DESKTOP:-}" ] || [ -n "$(ls /usr/share/xsessions /usr/share/wayland-sessions 2>/dev/null)" ]; }; then
  MENU="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
  mkdir -p "$MENU"
  printf '[Desktop Entry]\nType=Application\nName=Qubane\nComment=Chats that work in containers of their own\nIcon=/usr/local/lib/qubane/qubane/web/icon.svg\nExec=/usr/local/bin/qubane tray --anyway\nTerminal=false\nCategories=Development;Utility;\n' > "$MENU/qubane.desktop"
fi

# Containers of an older version are stopped. Their chats get a new one at the next use, with the packages of the old one.
SETUP="$(sed -n 's/^SETUP = "\(.*\)".*/\1/p' qubane/sandbox.py)"
[ -n "${QUBANE_DISTRO:-}" ] || docker ps -a --filter label=qubane.chat --format '{{.Names}} {{.Label "qubane.setup"}}' | while read -r name setup; do
  [ "$setup" = "$SETUP" ] || docker stop -t 2 "$name" >/dev/null || true
done

if [ -n "${MENU:-}" ]; then
  say "Installed. You find it in the menu of your desktop, or start it with: qubane web"
  python3 -c 'from qubane.tray import load; load()' >/dev/null 2>&1 || say "To have its icon in the panel, see: qubane tray"
else
  say "Installed. Start it with: qubane web"
fi
