#!/usr/bin/env bash
# Installer for the music recommender on a 64-bit Raspberry Pi OS Lite.
#
#   sudo bash install.sh
#
# It installs the system packages, creates a Python environment, downloads the AI model, writes the settings,
# and sets up three services: the recommendation server and the moOde helper (both always on), and a timer that
# looks for new songs every 2 hours. Safe to run again: it keeps your settings and skips what is already done.
#
# Options (all optional; you are asked for what is missing):
#   --library DIR        main music folder on THIS machine (optional: without it, mounted USB/NAS drives are found automatically)
#   --mpd-host HOST      moOde's address (e.g. moode.local)      --mpd-port N (6600)   --mpd-password PW
#   --data DIR           keep the data (index, embeddings, play log) in DIR instead of <project>/data; an existing one is used
#   --restore FILE.zip   add the databases from a backup zip that are missing (never overwrites existing data)
#   --no-auto-drives     only index --library; do not look for other drives (USB disks, NAS shares) that are mounted
#   --mpd-prefix NAME    the library's folder name inside moOde (e.g. NAS/Music); detected if left empty
#   --user NAME          Linux user the services run as (default: the user who ran sudo)
#   --alias NAME         also open the player at http://NAME.local/ with no port number (default: deeper)   --no-alias: skip
#   --yes                never ask questions, use defaults
#   --enable-timer       switch the 2-hourly scan/embed timer on even if lots of songs still need embedding
#   --quick              an update of the code only: no apt, no model download, no scan, no self-check (used by the updater)
#   --skip-apt  --skip-model  --no-systemd    (for testing)
set -euo pipefail

PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT"
ENV_FILE="$PROJECT/musicrec.env"
VENV="$PROJECT/.venv"
SYSTEMD_DIR="${MUSICREC_SYSTEMD_DIR:-/etc/systemd/system}"
LOG="$PROJECT/install.log"
exec > >(tee -a "$LOG") 2>&1

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[33mWARNING: %s\033[0m\n' "$*"; }
die()  { printf '\n\033[31mERROR: %s\033[0m\n(full log: %s)\n' "$*" "$LOG"; exit 1; }

# ---------------------------------------------------------------- settings: existing file < flags < questions
MUSICREC_AUTO_DRIVES="1"; MUSICREC_MODEL="clap"; MUSICREC_LIBRARY=""; MUSICREC_PORT="8780"; MUSICREC_HOST="0.0.0.0"
MPD_HOST=""; MPD_PORT="6600"; MPD_PASSWORD=""; MPD_PREFIX=""; MUSICREC_QUEUE_AHEAD="2";
if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE"; set +a; fi
: "${MUSICREC_ALIAS=deeper}"          # empty = switched off; an older settings file without the line gets the default
# settings of an older install (separate server on 8765, local only) -> the all-in-one program's defaults
[ "$MUSICREC_PORT" != "8765" ] || MUSICREC_PORT="8780"
[ "$MUSICREC_HOST" != "127.0.0.1" ] || MUSICREC_HOST="0.0.0.0"
REQS="$PROJECT/requirements-pi.txt"
DATA_DIR=""; RESTORE_ZIP=""
QUICK=0; YES=0; SKIP_APT=0; SKIP_MODEL=0; NO_SYSTEMD=0; ENABLE_TIMER=0; RUN_USER=""; PREFIX_GIVEN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --library) MUSICREC_LIBRARY="$2"; shift 2 ;;
    --mpd-host) MPD_HOST="$2"; shift 2 ;;
    --mpd-port) MPD_PORT="$2"; shift 2 ;;
    --mpd-password) MPD_PASSWORD="$2"; shift 2 ;;
    --mpd-prefix) MPD_PREFIX="$2"; PREFIX_GIVEN=1; shift 2 ;;
    --user) RUN_USER="$2"; shift 2 ;;
    --alias) MUSICREC_ALIAS="$2"; shift 2 ;;
    --no-alias) MUSICREC_ALIAS=""; shift ;;
    --yes) YES=1; shift ;;
    --quick) QUICK=1; shift ;;
    --enable-timer) ENABLE_TIMER=1; shift ;;
    --requirements) REQS="$2"; shift 2 ;;
    --skip-apt) SKIP_APT=1; shift ;;
    --skip-model) SKIP_MODEL=1; shift ;;
    --no-systemd) NO_SYSTEMD=1; shift ;;
    --data) DATA_DIR="$2"; shift 2 ;;
    --restore) RESTORE_ZIP="$2"; shift 2 ;;
    --no-auto-drives) MUSICREC_AUTO_DRIVES=0; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) die "unknown option: $1 (see: bash install.sh --help)" ;;
  esac
done

ask() {   # ask VAR "question" "default"   (keeps a value that is already set)
  local var="$1" q="$2" def="${3:-}" ans
  if [ -n "${!var:-}" ]; then return; fi
  if [ "$YES" = 1 ] || [ ! -t 0 ]; then printf -v "$var" '%s' "$def"; return; fi
  read -r -p "$q${def:+ [$def]}: " ans
  printf -v "$var" '%s' "${ans:-$def}"
}
plain() { case "$2" in *'"'*|*'$'*|*'`'*|*$'\n'*) die "$1 must not contain \" \$ or \` characters";; esac; }
as_user() { if [ "$(id -u)" -eq 0 ]; then sudo -u "$RUN_USER" -H "$@"; else "$@"; fi; }

# ---------------------------------------------------------------- 1. checks
say "1/8  Checking this machine"
if [ "$NO_SYSTEMD" = 0 ] || [ "$SKIP_APT" = 0 ]; then
  [ "$(id -u)" -eq 0 ] || die "please run with sudo:  sudo bash install.sh"
fi
[ -n "$RUN_USER" ] || RUN_USER="${SUDO_USER:-$(id -un)}"
[ "$RUN_USER" != "root" ] || die "run it with sudo from your normal user (not logged in as root), or pass --user NAME"
id "$RUN_USER" >/dev/null 2>&1 || die "no such user: $RUN_USER"
ARCH="$(uname -m)"
case "$ARCH" in
  aarch64|arm64) ;;
  armv7l|armv6l) die "this is a 32-bit system ($ARCH). PyTorch needs 64-bit: reinstall Raspberry Pi OS Lite (64-bit)." ;;
  *) warn "unusual CPU type '$ARCH' (expected aarch64 on a Pi); continuing" ;;
esac
FREE_MB=$(df -Pm "$PROJECT" | awk 'NR==2{print $4}')
NEED_MB=3000; [ "$QUICK" = 0 ] || NEED_MB=300
[ "$FREE_MB" -ge "$NEED_MB" ] || die "only ${FREE_MB} MB free here; about ${NEED_MB} MB are needed"
MEM_MB=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo)
echo "user: $RUN_USER | cpu: $ARCH | memory: ${MEM_MB} MB | free disk: ${FREE_MB} MB | folder: $PROJECT"
[ "$MEM_MB" -ge 1500 ] || warn "less than 2 GB of memory: embedding new songs may fail here. Serving works fine."
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null || die "Python 3.9 or newer is required"

# ---------------------------------------------------------------- 2. questions
say "2/8  Settings"
ask MUSICREC_LIBRARY "Folder with your music on this machine (e.g. /mnt/nas/Music; empty = only drives found automatically)" ""
if [ -z "$MUSICREC_LIBRARY" ]; then
  [ "$MUSICREC_AUTO_DRIVES" != 0 ] || die "no music folder given and drive detection is off: give --library DIR (or drop --no-auto-drives)"
  echo "No main music folder: music on mounted USB disks and NAS shares (under /media and /mnt) is found automatically."
  [ "$PREFIX_GIVEN" = 1 ] || { [ -n "$MPD_PREFIX" ] || MPD_PREFIX="@leaf"; }     # match moOde's songs by album folder + file name
else
  as_user test -d "$MUSICREC_LIBRARY" || die "'$MUSICREC_LIBRARY' is not a folder that user '$RUN_USER' can read"
fi
ask MPD_HOST "moOde's address (e.g. moode.local; leave empty to skip the moOde helper for now)" ""
if [ -n "$MPD_HOST" ]; then
  ask MPD_PORT "MPD port" "6600"
  ask MPD_PASSWORD "MPD password (empty if none)" ""
fi
for v in MUSICREC_LIBRARY MPD_HOST MPD_PORT MPD_PASSWORD MPD_PREFIX; do plain "$v" "${!v}"; done
echo "music folder: $MUSICREC_LIBRARY | moOde: ${MPD_HOST:-(not set)}"

# ---------------------------------------------------------------- 3. system packages
say "3/8  System packages (ffmpeg, python venv)"
if [ "$SKIP_APT" = 1 ] || [ "$QUICK" = 1 ]; then echo "skipped"; else
  apt-get update -y
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip ffmpeg libgomp1 ca-certificates
fi

# ---------------------------------------------------------------- 4. python environment
say "4/8  Python environment and libraries (PyTorch is large: this can take 10-20 minutes)"
[ -n "$DATA_DIR" ] || DATA_DIR="$PROJECT/data"
as_user mkdir -p "$DATA_DIR"
# a venv left half-finished by an earlier run that pulled the huge NVIDIA packages: start it afresh
if ls -d "$VENV"/lib/python*/site-packages/nvidia* >/dev/null 2>&1; then
  echo "Removing an earlier unfinished Python environment that is full of unneeded NVIDIA packages"; rm -rf "$VENV"
fi
[ -x "$VENV/bin/python" ] || as_user python3 -m venv "$VENV"
# pip unpacks big files into a temporary folder. On moOde /tmp lives in memory (small), so use a folder next to the project.
PIPTMP="$PROJECT/.piptmp"; mkdir -p "$PIPTMP"; chown "$RUN_USER" "$PIPTMP" 2>/dev/null || true
trap 'rm -rf "$PIPTMP"' EXIT
pipx() { as_user env TMPDIR="$PIPTMP" "$VENV/bin/pip" "$@"; }
[ "$QUICK" = 1 ] || pipx install --no-cache-dir --upgrade pip wheel
# The default PyTorch for ARM pulls several GB of NVIDIA CUDA packages that a Pi cannot use. Take the small CPU-only build first.
if [ "$REQS" = "$PROJECT/requirements-pi.txt" ] && [ "$QUICK" = 0 ]; then
  pipx install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu
fi
pipx install --no-cache-dir -r "$REQS"
rm -rf "$PIPTMP"

# ---------------------------------------------------------------- 5. the model
say "5/8  AI model ($MUSICREC_MODEL): downloading once, then it is used offline"
HF_DIR="$PROJECT/hf_cache"
if [ "$SKIP_MODEL" = 1 ] || [ "$QUICK" = 1 ]; then echo "skipped"; else
  as_user env HF_HOME="$HF_DIR" HF_HUB_OFFLINE=0 MUSICREC_ENV=/nonexistent "$VENV/bin/python" - <<PY
import sys
sys.path.insert(0, "$PROJECT")
import embed
embed.Embedder("$MUSICREC_MODEL")
print("model downloaded and loads correctly")
PY
fi

# ---------------------------------------------------------------- 6. settings file
say "Your data"
if [ -n "$RESTORE_ZIP" ]; then
  [ -f "$RESTORE_ZIP" ] || die "backup file not found: $RESTORE_ZIP"
  as_user env MUSICREC_ENV=/nonexistent MUSICREC_DATA="$DATA_DIR" "$VENV/bin/python" restore_data.py "$RESTORE_ZIP" --into "$DATA_DIR" || warn "the backup could not be fully restored"
fi
EXISTING="$(as_user env MUSICREC_ENV=/nonexistent MUSICREC_DATA="$DATA_DIR" "$VENV/bin/python" restore_data.py --report --into "$DATA_DIR" 2>/dev/null || true)"
if [ -n "$EXISTING" ] && ! echo "$EXISTING" | grep -q "no data yet"; then
  echo "Found existing data in $DATA_DIR: it is kept and used, and new plays and songs are added to it:"
  echo "$EXISTING" | sed 's/^/   /'
else
  echo "No existing data in $DATA_DIR (a fresh start)."
fi

say "6/8  Writing $ENV_FILE"
if [ -n "$MPD_HOST" ] && [ "$PREFIX_GIVEN" = 0 ] && [ -z "$MPD_PREFIX" ] && [ -n "$MUSICREC_LIBRARY" ]; then
  echo "looking for the folder name moOde uses for your music ..."
  DETECT="$(as_user env MUSICREC_ENV=/nonexistent MUSICREC_LIBRARY="$MUSICREC_LIBRARY" MPD_HOST="$MPD_HOST" \
            MPD_PORT="$MPD_PORT" MPD_PASSWORD="$MPD_PASSWORD" "$VENV/bin/python" check_install.py --detect-prefix || true)"
  case "$DETECT" in
    PREFIX=*) MPD_PREFIX="${DETECT#PREFIX=}"; echo "found: '$MPD_PREFIX'" ;;
    *) warn "could not detect it ($DETECT)"
       ask MPD_PREFIX "The library's folder name in moOde (e.g. NAS/Music)" "" ;;
  esac
fi
plain MPD_PREFIX "$MPD_PREFIX"
[ ! -f "$ENV_FILE" ] || cp -p "$ENV_FILE" "$ENV_FILE.bak"          # keep the previous settings file
umask 077
cat > "$ENV_FILE" <<EOF
# Written by install.sh. Edit, then:  sudo systemctl restart musicrec
MUSICREC_LIBRARY="$MUSICREC_LIBRARY"
MUSICREC_MODEL="$MUSICREC_MODEL"
MUSICREC_DATA="$DATA_DIR"
HF_HOME="$HF_DIR"
MUSICREC_HOST="$MUSICREC_HOST"
MUSICREC_PORT="$MUSICREC_PORT"
MPD_HOST="$MPD_HOST"
MPD_PORT="$MPD_PORT"
MPD_PASSWORD="$MPD_PASSWORD"
MPD_PREFIX="$MPD_PREFIX"
MUSICREC_QUEUE_AHEAD="$MUSICREC_QUEUE_AHEAD"
MUSICREC_AUTO_DRIVES="$MUSICREC_AUTO_DRIVES"
MUSICREC_ALIAS="$MUSICREC_ALIAS"
EOF
chown "$RUN_USER" "$ENV_FILE" 2>/dev/null || true
umask 022
chmod +x "$PROJECT/deploy/alias.sh" "$PROJECT/deploy/alias-publish.sh" "$PROJECT/install.sh" "$PROJECT/uninstall.sh" "$PROJECT/bin/musicrec" "$PROJECT/deploy/selfupdate.sh" 2>/dev/null || true

# ---------------------------------------------------------------- 7. services
say "7/8  Services"
EMB_N="$(as_user "$VENV/bin/python" -c "
import store
print(store.open_emb().execute('select count(*) from emb where model=?', ('$MUSICREC_MODEL',)).fetchone()[0])" 2>/dev/null || echo 0)"
if [ "$NO_SYSTEMD" = 1 ]; then echo "skipped (--no-systemd)"; else
  # an older install had three separate services: remove them (the one musicrec.service replaces them all)
  for old in musicrec-server musicrec-helper musicrec-ui musicrec-update-force; do
    if [ -f "$SYSTEMD_DIR/$old.service" ]; then
      systemctl disable --now "$old.service" >/dev/null 2>&1 || true
      rm -f "$SYSTEMD_DIR/$old.service"
    fi
  done
  rm -f /etc/sudoers.d/musicrec-ui
  for unit in musicrec musicrec-update musicrec-selfupdate; do
    sed -e "s|@USER@|$RUN_USER|g" -e "s|@PROJECT@|$PROJECT|g" "deploy/$unit.service" > "$SYSTEMD_DIR/$unit.service"
  done
  cp deploy/musicrec-update.timer "$SYSTEMD_DIR/musicrec-update.timer"
  ln -sf "$PROJECT/bin/musicrec" /usr/local/bin/musicrec
  # let the page start/stop the embedder service and start the self-update (exactly these three commands, nothing else)
  SYSTEMCTL="$(readlink -f "$(command -v systemctl)")"
  SUDOERS_TMP="$(mktemp)"
  cat > "$SUDOERS_TMP" <<SUDO
$RUN_USER ALL=(root) NOPASSWD: $SYSTEMCTL start --no-block musicrec-update.service, $SYSTEMCTL stop musicrec-update.service, $SYSTEMCTL start --no-block musicrec-selfupdate.service
SUDO
  if command -v visudo >/dev/null && visudo -cf "$SUDOERS_TMP" >/dev/null; then
    install -m 440 -o root -g root "$SUDOERS_TMP" /etc/sudoers.d/musicrec
  else warn "could not install the sudo rule for the control page; it will start the embedder without the service limits"; fi
  rm -f "$SUDOERS_TMP"
  # the Room correction helper gives MPD its two test clips as files, through a folder in MPD's own music folder (empty outside a
  # session). Only when MPD runs on this machine; without it the clips are streamed, which can drop out.
  MPD_MUSIC="$(awk '$1=="music_directory"{gsub(/"/,"",$2); print $2; exit}' /etc/mpd.conf 2>/dev/null || true)"
  if [ -n "$MPD_MUSIC" ] && [ -d "$MPD_MUSIC" ]; then
    CLIPS_DIR="$MPD_MUSIC/room-correction-clips"
    if [ -L "$CLIPS_DIR" ] || ! install -d -m 755 -o "$RUN_USER" "$CLIPS_DIR"; then
      warn "could not make $CLIPS_DIR; the room correction clips will be streamed"
    else echo "room correction clips: $CLIPS_DIR"; fi
  fi
  systemctl daemon-reload
  systemctl enable musicrec.service
  systemctl restart musicrec.service                   # also picks up changed settings on a re-install
  [ -n "$MPD_HOST" ] || echo "no moOde address given: the helper is off (recommender and control page still run). Later: set MPD_HOST in musicrec.env, then: sudo systemctl restart musicrec"

  # the address with no port number (http://deeper.local/): a separate nginx site file + a name announcement
  if [ -n "$MUSICREC_ALIAS" ]; then
    echo "setting up http://$MUSICREC_ALIAS.local/ ..."
    APTFLAG=""; { [ "$SKIP_APT" = 1 ] || [ "$QUICK" = 1 ]; } || APTFLAG="--apt"
    ALIAS_SYSTEMD_DIR="$SYSTEMD_DIR" bash "$PROJECT/deploy/alias.sh" setup "$MUSICREC_ALIAS" "$MUSICREC_PORT" $APTFLAG \
      || warn "could not set up http://$MUSICREC_ALIAS.local/ (the player still works at port $MUSICREC_PORT)"
  else
    bash "$PROJECT/deploy/alias.sh" remove >/dev/null 2>&1 || true
  fi

  # the 2-hourly timer: only switch it on by itself when little is waiting; a first full run on a Pi takes days
  if [ "$QUICK" = 1 ]; then
    echo "quick update: the 2-hourly timer is left as it was"
  else
  echo "scanning the music folder to see what still needs embedding ..."
  WAITING="$(as_user "$VENV/bin/python" update.py --dry-run 2>&1 | tee /dev/stderr | grep -oE '[0-9]+ songs need' | grep -oE '^[0-9]+' || true)"
  WAITING="${WAITING:-0}"
  if [ "$WAITING" -le 300 ] || [ "$ENABLE_TIMER" = 1 ]; then
    systemctl enable --now musicrec-update.timer
    echo "timer on: new songs are looked for every 2 hours"
  else
    warn "$WAITING songs still need embedding. On a Pi that takes days, so the timer is NOT switched on."
    echo "   Fastest: copy data/ from the Mac (see deploy/README.md), then: sudo systemctl enable --now musicrec-update.timer"
    echo "   Or accept the long run:  sudo systemctl enable --now musicrec-update.timer"
  fi
  fi
fi

# ---------------------------------------------------------------- 8. final check
if [ "$QUICK" = 1 ]; then say "Done (quick update)"; exit 0; fi
say "8/8  Checking the installation (loads the model and embeds one song: a minute or two on a Pi)"
as_user "$VENV/bin/python" check_install.py || warn "some checks failed: see the FAIL lines above"

say "Done"
cat <<EOF
Your data:           $DATA_DIR  (kept on reinstall; download it from the control page, or: musicrec backup)
Everyday commands:   musicrec status | musicrec logs | musicrec recent | musicrec check
Player page:         ${MUSICREC_ALIAS:+http://$MUSICREC_ALIAS.local/   or }http://$(hostname).local:$MUSICREC_PORT
Settings:            $ENV_FILE
Embeddings so far:   $EMB_N songs
EOF
if [ "${EMB_N:-0}" -eq 0 ]; then
  echo
  echo "No embeddings yet. Copy data/ from your Mac now (the server picks it up within a minute):"
  echo "   rsync -av --ignore-existing data/ $RUN_USER@$(hostname).local:$DATA_DIR/"
  echo "(--ignore-existing: anything already on the Pi is never overwritten)"
fi
