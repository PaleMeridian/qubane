#!/usr/bin/env bash
# Removes Qubane. Your chats are kept, unless you add --delete-chats.
set -uo pipefail
stop() { printf 'Not removed. %s\n' "$*" >&2; exit 1; }
[ "$(id -u)" -ne 0 ] || stop "Run this as your normal user, not as root."
command -v qubane >/dev/null || stop "Qubane isn't installed here."
DATA="$(python3 -c 'import json; print(json.load(open("/etc/qubane.json"))["data"])' 2>/dev/null || true)"
PID="$(cat "$DATA/locks/web" 2>/dev/null)"
[ -z "$DATA" ] || [ ! -e "$DATA/locks/web" ] || flock -n "$DATA/locks/web" true || stop "Qubane is running. Choose Quit at its icon, or press Ctrl+C in its window, then run this again.${PID:+ If it has neither, end it with: kill $PID}"
LIST="$(qubane list)" || stop "Qubane could not list your chats. Is Docker running? Try: sudo service docker start"
CHATS="$(printf '%s\n' "$LIST" | grep -oE '^[a-z0-9]{8}  ' | tr -d ' ')"

if [ "${1:-}" = "--delete-chats" ]; then
  read -r -p "Delete all chats and their workspaces? Copies of their archives are kept. [y/N] " answer
  [ "$answer" = y ] || { echo "Nothing was changed."; exit 0; }
  for chat in $CHATS; do qubane delete "$chat" --yes || stop "One chat could not be deleted."; done
elif [ -n "$CHATS" ]; then
  echo "Your chats' files are kept as disk images that only Qubane can open. Installing Qubane again brings them back."
  echo "To copy files out first, stop here and use: qubane open CHAT"
  read -r -p "Remove Qubane now? [y/N] " answer
  [ "$answer" = y ] || { echo "Nothing was changed."; exit 0; }
  for chat in $CHATS; do qubane stop "$chat" >/dev/null || stop "One chat could not be stopped."; done
  for folder in "$DATA"/chats/*/; do  # also those of subagents, which the list leaves out
    chat="$(basename "$folder")"
    [ -d "$folder" ] || continue
    sudo -n /usr/local/libexec/qubane-helper hub-down "$chat" || stop "Close programs that have files of chat $chat open."
    for disk in workspace temp archive changes; do
      sudo -n /usr/local/libexec/qubane-helper disk-down "$chat" "$disk" || stop "Close programs that have files of chat $chat open."
    done
  done
fi
docker ps -aq --filter label=qubane.browser | xargs -r docker rm -f >/dev/null
docker ps -aq --filter label=qubane.claude | xargs -r docker rm -f >/dev/null
docker ps -aq --filter label=qubane.chat | xargs -r docker rm -f >/dev/null
[ -z "$(docker ps -aq --filter label=qubane.chat)" ] || stop "Some containers could not be removed."
docker network rm qubane >/dev/null 2>&1
docker image rm qubane-base:latest qubane-browser:latest qubane-claude:latest qubane-antigravity:latest >/dev/null 2>&1
docker images -q qubane-chat | sort -u | xargs -r docker image rm -f >/dev/null 2>&1
sudo /usr/local/libexec/qubane-helper network-down || stop "sudo did not work."
[ ! -e "$DATA/locks/tray" ] || flock -n "$DATA/locks/tray" true || kill "$(cat "$DATA/locks/tray")"  # only its icon is left
rm -f "${XDG_DATA_HOME:-$HOME/.local/share}/applications/qubane.desktop" "${XDG_CONFIG_HOME:-$HOME/.config}/autostart/qubane.desktop"
sudo rm -rf /usr/local/lib/qubane || stop "sudo did not work."
sudo rm -f /usr/local/libexec/qubane-helper /usr/local/bin/qubane /etc/sudoers.d/qubane /etc/qubane.json || stop "sudo did not work."
echo "Removed. Your settings, sign-ins and API keys, and what you kept, are still in ${DATA:-your qubane folder}. Delete that folder if you don't want them any more."
echo "Docker may still hold build files from Qubane's image. This clears all of Docker's build files: docker builder prune"
