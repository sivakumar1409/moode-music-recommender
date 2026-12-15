#!/usr/bin/env bash
# Announces NAME.local on the network (mDNS, via avahi) with this Pi's current IPv4 address, and keeps doing so if the
# address changes. Run by musicrec-alias.service:  alias-publish.sh NAME
NAME="${1:?usage: alias-publish.sh NAME}"
PUB=""; LAST=""
stop() { [ -z "$PUB" ] || kill "$PUB" 2>/dev/null; }
trap 'stop; exit 0' EXIT TERM INT
while true; do
  IP="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | head -1 || true)"
  if [ -n "$IP" ] && { [ "$IP" != "$LAST" ] || [ -z "$PUB" ] || ! kill -0 "$PUB" 2>/dev/null; }; then
    stop
    avahi-publish -a -R "$NAME.local" "$IP" >/dev/null 2>&1 &
    PUB=$!; LAST="$IP"
  fi
  sleep 30
done
