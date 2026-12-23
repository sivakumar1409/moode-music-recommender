#!/usr/bin/env bash
# Removes the services. Keeps your data (index, embeddings, play log) unless you pass --purge.
#   sudo bash uninstall.sh [--purge]
set -euo pipefail
PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYSTEMD_DIR="${MUSICREC_SYSTEMD_DIR:-/etc/systemd/system}"
[ "$(id -u)" -eq 0 ] || { echo "please run with sudo"; exit 1; }

for u in musicrec.service musicrec-ui.service musicrec-helper.service musicrec-server.service musicrec-update.timer musicrec-update.service musicrec-update-force.service; do
  systemctl disable --now "$u" 2>/dev/null || true
  rm -f "$SYSTEMD_DIR/$u"
done
bash "$PROJECT/deploy/alias.sh" remove >/dev/null 2>&1 || true      # the address with no port number
systemctl daemon-reload
MPD_MUSIC="$(awk '$1=="music_directory"{gsub(/"/,"",$2); print $2; exit}' /etc/mpd.conf 2>/dev/null || true)"
if [ -n "$MPD_MUSIC" ] && [ -d "$MPD_MUSIC/room-correction-clips" ]; then
  rm -f "$MPD_MUSIC/room-correction-clips/1_level_check_left_then_right.flac" "$MPD_MUSIC/room-correction-clips/2_stereo_sweep_48k.flac"
  rmdir "$MPD_MUSIC/room-correction-clips" 2>/dev/null || true
fi
rm -f /usr/local/bin/musicrec /etc/sudoers.d/musicrec /etc/sudoers.d/musicrec-ui
echo "services removed."
if [ "${1:-}" = "--purge" ]; then
  rm -rf "$PROJECT/.venv" "$PROJECT/hf_cache" "$PROJECT/musicrec.env"
  echo "removed the Python environment, the downloaded model and the settings file."
  echo "your data/ folder (index, embeddings, play log) is untouched; delete it yourself if you want."
fi
