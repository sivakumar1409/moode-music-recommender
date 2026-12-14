#!/usr/bin/env bash
# Self-update: download the newest RELEASE (git tag vMAJOR.MINOR.PATCH) from GitHub and install it. Started as root by musicrec-selfupdate.service
# (the web page's "Update now" button starts that service). It is a separate service on purpose: the install restarts
# the web app, and this keeps going while that happens.
#
#   selfupdate.sh USER PROJECT_DIR
#
# Environment (all optional): MUSICREC_DATA (default PROJECT/data); for tests: MUSICREC_UPDATE_TAG (skip asking GitHub which
#   release is newest), MUSICREC_UPDATE_URL (a different archive URL), MUSICREC_UPDATE_INSTALL (a different install command).
# Safe by design: code only. data/, .venv, hf_cache and musicrec.env are never in the archive and are never touched.
# If the install fails, the previous code is put back and the service is restarted, and the page says so.
set -uo pipefail

RUN_USER="${1:?usage: selfupdate.sh USER PROJECT_DIR}"
PROJECT="${2:?usage: selfupdate.sh USER PROJECT_DIR}"
REPO="sivakumar1409/moode-music-recommender"
TAG="${MUSICREC_UPDATE_TAG:-}"
REF="$TAG"
DATA="${MUSICREC_DATA:-$PROJECT/data}"
STATE="$DATA/selfupdate.json"
LOG="$DATA/selfupdate.log"
mkdir -p "$DATA"

STARTED="$(date +%s)"
FROM="$(head -1 "$PROJECT/VERSION" 2>/dev/null | tr -d ' \r' | grep -E '^v?[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$' | sed 's/^v//')"; FROM="${FROM:-unknown}"
TO=""
log() { printf '%s  %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG"; }
state() {   # state PHASE "message" [ok]   ok: true / false once finished, absent while running
  local msg; msg="$(printf '%s' "$2" | tr -d '"\\' | tr '\n' ' ' | cut -c1-300)"
  printf '{"phase":"%s","message":"%s","ref":"%s","from":"%s","to":"%s","started":%s,"updated":%s%s}\n' \
    "$1" "$msg" "$REF" "${FROM:-unknown}" "${TO:-}" "$STARTED" "$(date +%s)" "${3:+,\"ok\":$3}" > "$STATE.tmp" && mv -f "$STATE.tmp" "$STATE"
  chown "$RUN_USER" "$STATE" 2>/dev/null || true
}
fail() { log "FAILED: $*"; state failed "$*" false; exit 1; }

exec 9>"$DATA/selfupdate.lock"
flock -n 9 || { log "another update is already running"; exit 0; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
# ---- 0. which release is newest?
state checking "Looking up the newest release on GitHub"
if [ -z "$TAG" ]; then
  TAG="$(python3 "$PROJECT/versioning.py" latest 2>"$TMP/why")" || fail "$(cat "$TMP/why" 2>/dev/null | head -1 | cut -c1-200)"
  [ -n "$TAG" ] || fail "no release found on GitHub"
fi
REF="$TAG"
log "update started (installed: $FROM, newest release: $TAG)"

# ---- 1. download
state downloading "Downloading $TAG from GitHub"
URL="${MUSICREC_UPDATE_URL:-https://codeload.github.com/$REPO/tar.gz/refs/tags/$TAG}"
curl -fsSL --retry 2 --connect-timeout 15 --max-time 300 "$URL" -o "$TMP/src.tgz" || fail "download failed: is the internet reachable from the Pi, and does the release '$TAG' exist?"

# ---- 2. check the archive before touching anything
state checking "Checking the download"
tar -tzf "$TMP/src.tgz" > "$TMP/list" 2>/dev/null || fail "the download is not a valid archive"
TOP="$(head -1 "$TMP/list" | cut -d/ -f1)"
for f in install.sh musicrec_app.py webui.py update.py; do
  grep -qx "$TOP/$f" "$TMP/list" || fail "the download is missing $f: not touching the installed copy"
done
TO="$(tar -xzOf "$TMP/src.tgz" "$TOP/VERSION" 2>/dev/null | head -1 | tr -d ' \r')"
TO="${TO#v}"
[ "$TO" = "${TAG#v}" ] || fail "the release $TAG contains version '${TO:-none}': it was not tagged correctly, not installing it"
log "downloaded version $TO"
if [ "$FROM" != unknown ] && [ "${MUSICREC_UPDATE_FORCE:-0}" != 1 ]; then
  CMP="$(python3 "$PROJECT/versioning.py" cmp "$TO" "$FROM" 2>/dev/null || echo 1)"
  if [ "$CMP" = 0 ]; then log "already at $FROM: nothing to do"; state done "Already up to date ($FROM)" true; exit 0; fi
  if [ "$CMP" = -1 ]; then log "installed $FROM is newer than the release $TO: nothing to do"; state done "This copy ($FROM) is newer than the newest release ($TO): nothing to do" true; exit 0; fi
fi

# ---- 3. back up the current code (not data, not the environment) so a failure can be undone
state backup "Saving the current version so it can be restored"
BACKUP="$DATA/previous-code.tgz"
tar -czf "$BACKUP.tmp" -C "$PROJECT" --exclude=./data --exclude=./.venv --exclude=./hf_cache --exclude=./.piptmp \
    --exclude='./musicrec.env*' --exclude=./install.log --exclude=./__pycache__ --exclude='./*/__pycache__' . 2>>"$LOG" \
  && mv -f "$BACKUP.tmp" "$BACKUP" || fail "could not save the current version (disk full?)"
chown "$RUN_USER" "$BACKUP" 2>/dev/null || true

restore() {
  log "putting the previous version back"
  tar -xzf "$BACKUP" -C "$PROJECT" 2>>"$LOG" || log "WARNING: could not restore the previous code from $BACKUP"
  chown -R "$RUN_USER" "$PROJECT" 2>/dev/null || true
  [ -n "${MUSICREC_UPDATE_INSTALL:-}" ] || systemctl restart musicrec.service 2>>"$LOG" || true
}

# ---- 4. put the new code in place, then run the installer's quick mode (packages, services, restart)
state installing "Installing the new version (this restarts the page; music keeps playing)"
tar -xzf "$TMP/src.tgz" -C "$PROJECT" --strip-components=1 2>>"$LOG" || { restore; fail "could not unpack the new code: the previous version was restored"; }
chown -R "$RUN_USER" "$PROJECT" 2>/dev/null || true
chmod +x "$PROJECT/install.sh" "$PROJECT/bin/musicrec" "$PROJECT/deploy/selfupdate.sh" 2>/dev/null || true
if [ -n "${MUSICREC_UPDATE_INSTALL:-}" ]; then
  eval "$MUSICREC_UPDATE_INSTALL" >>"$LOG" 2>&1; RC=$?
else
  ( cd "$PROJECT" && bash install.sh --quick --yes --user "$RUN_USER" >>"$LOG" 2>&1 ); RC=$?
fi
if [ "$RC" -ne 0 ]; then
  restore
  fail "the installer failed (see $LOG): the previous version was restored"
fi

# ---- 5. record the new version, wait for the app to answer
state restarting "Waiting for the player page to come back"
PORT="$(grep -o 'MUSICREC_PORT="[0-9]*"' "$PROJECT/musicrec.env" 2>/dev/null | grep -o '[0-9]\+' | head -1)"
if [ -z "${MUSICREC_UPDATE_INSTALL:-}" ]; then
  for _ in $(seq 1 60); do
    curl -fsS --max-time 3 "http://127.0.0.1:${PORT:-8780}/health" >/dev/null 2>&1 && break
    sleep 2
  done
  if ! curl -fsS --max-time 3 "http://127.0.0.1:${PORT:-8780}/health" >/dev/null 2>&1; then
    restore
    fail "the new version did not start: the previous version was restored"
  fi
fi
log "updated $FROM -> $TO"
state done "Updated to version $TO" true
