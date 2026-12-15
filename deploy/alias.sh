#!/usr/bin/env bash
# Gives the player page its own address with no port number:  http://NAME.local/   (default NAME: deeper)
#
#   sudo bash deploy/alias.sh setup NAME PORT [--apt]     # PORT = where the player runs (8780)
#   sudo bash deploy/alias.sh remove
#
# What it does (nothing of moOde's own is edited):
#   1. a separate nginx site file: requests for NAME.local on port 80 go to the player; everything else still goes to moOde
#   2. a small service that announces NAME.local on the network next to moOde's own name (needs avahi-utils)
# It never stops the install: if something is missing it says what and carries on. The nginx change is tested
# first (nginx -t) and taken back if it does not work.
# Test settings: ALIAS_NGINX_DIR, ALIAS_SYSTEMD_DIR, ALIAS_DRY=1 (no nginx/systemctl/apt calls).
set -uo pipefail
NGX="${ALIAS_NGINX_DIR:-/etc/nginx}"
SYSD="${ALIAS_SYSTEMD_DIR:-/etc/systemd/system}"
DRY="${ALIAS_DRY:-0}"
PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONF_NAME="musicrec-alias.conf"
warn() { printf '\033[33mnote: %s\033[0m\n' "$*"; }

remove_conf() {
  for d in "$NGX/sites-enabled" "$NGX/conf.d"; do rm -f "$d/$CONF_NAME"; done
  rm -f "$NGX/sites-available/$CONF_NAME"
}
reload_nginx() {
  [ "$DRY" = 1 ] && return 0
  systemctl reload nginx 2>/dev/null || nginx -s reload 2>/dev/null
}

if [ "${1:-}" = "remove" ]; then
  [ "$DRY" = 1 ] || { systemctl disable --now musicrec-alias.service >/dev/null 2>&1 || true; }
  rm -f "$SYSD/musicrec-alias.service"
  [ "$DRY" = 1 ] || systemctl daemon-reload 2>/dev/null || true
  if ls "$NGX"/*/"$CONF_NAME" >/dev/null 2>&1; then remove_conf; reload_nginx || true; fi
  echo "the $CONF_NAME site and the name announcement are removed."
  exit 0
fi

[ "${1:-}" = "setup" ] || { echo "usage: alias.sh setup NAME PORT [--apt] | remove"; exit 2; }
NAME="${2:-}"; PORT="${3:-8780}"; APT=0; [ "${4:-}" = "--apt" ] && APT=1
if [ -z "$NAME" ]; then echo "no alias name: skipped"; exit 0; fi
case "$NAME" in
  *[!a-z0-9-]*|-*|*-) echo "the alias name must be lowercase letters, digits and hyphens (got '$NAME'): skipped"; exit 2 ;;
esac
[ "${#NAME}" -le 40 ] || { echo "the alias name is too long: skipped"; exit 2; }
case "$PORT" in *[!0-9]*|'') echo "bad port '$PORT'"; exit 2 ;; esac
if [ "$DRY" != 1 ] && [ "$NAME" = "$(hostname | tr 'A-Z' 'a-z')" ]; then
  warn "'$NAME' is already this Pi's own name; choose another alias"; exit 0
fi

# ---- 1. the web server rule
if [ "$DRY" != 1 ] && ! command -v nginx >/dev/null; then
  warn "moOde's web server (nginx) was not found here, so $NAME.local is not set up. The player stays at http://<this Pi>:$PORT/"
  exit 0
fi
if   [ -d "$NGX/sites-enabled" ]; then DEST="$NGX/sites-enabled"
elif [ -d "$NGX/conf.d" ];        then DEST="$NGX/conf.d"
else warn "no nginx site folder found in $NGX: $NAME.local is not set up"; exit 0; fi
OLD=""; [ -f "$DEST/$CONF_NAME" ] && OLD="$(cat "$DEST/$CONF_NAME")"
cat > "$DEST/$CONF_NAME" <<'CONF'
# Written by the Deeper moOde installer (deploy/alias.sh). moOde's own site is not changed.
# Requests for @NAME@.local on port 80 go to the player; any other name still reaches moOde.
server {
    listen 80;
    server_name @NAME@.local;
    client_max_body_size 512m;
    location / {
        proxy_pass http://127.0.0.1:@PORT@;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }
}
CONF
sed -i -e "s|@NAME@|$NAME|g" -e "s|@PORT@|$PORT|g" "$DEST/$CONF_NAME"
if [ "$DRY" != 1 ]; then
  if ! nginx -t >/dev/null 2>&1; then
    warn "nginx did not accept the new site file ($(nginx -t 2>&1 | tail -1)); it was taken back. $NAME.local is not set up."
    if [ -n "$OLD" ]; then printf '%s\n' "$OLD" > "$DEST/$CONF_NAME"; else rm -f "$DEST/$CONF_NAME"; fi
    exit 0
  fi
  reload_nginx || warn "could not reload nginx; run: sudo systemctl reload nginx"
  sleep 1
  if ! curl -fsS -m 5 -H "Host: $NAME.local" "http://127.0.0.1/health" 2>/dev/null | grep -q '"ok"'; then
    echo "note: $NAME.local does not reach the player yet (is musicrec running? it may still be starting)."
    echo "      Check later with: musicrec check"
  fi
fi

# ---- 2. the name on the network
if [ "$DRY" != 1 ] && ! command -v avahi-publish >/dev/null; then
  if [ "$APT" = 1 ]; then
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends avahi-utils >/dev/null 2>&1 || true
  fi
  command -v avahi-publish >/dev/null || { warn "avahi-utils is missing, so $NAME.local is not announced (the web rule is in place). Install it: sudo apt install avahi-utils, then re-run the installer."; exit 0; }
fi
sed -e "s|@NAME@|$NAME|g" -e "s|@PROJECT@|$PROJECT|g" "$PROJECT/deploy/musicrec-alias.service" > "$SYSD/musicrec-alias.service"
if [ "$DRY" != 1 ]; then
  systemctl daemon-reload
  systemctl enable musicrec-alias.service >/dev/null 2>&1
  systemctl restart musicrec-alias.service
fi
echo "http://$NAME.local/ now opens the player (and http://$NAME.local/ works next to http://$(hostname).local/ for moOde)."
exit 0
