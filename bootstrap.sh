#!/usr/bin/env bash
# One-line installer for the Raspberry Pi. Downloads the code from GitHub (no git needed)
# and runs install.sh. All arguments are passed on to install.sh.
#
#   curl -fsSL https://raw.githubusercontent.com/sivakumar1409/moode-music-recommender/main/bootstrap.sh \
#     | sudo bash -s -- --mpd-host localhost --library /mnt/NAS/Music
#
# Environment (optional):
#   MUSICREC_DIR     where to put the code   (default: ~/music-recommender of the sudo user)
#   MUSICREC_REF     release tag, tag or branch to fetch  (default: the newest release; main if there is none yet)
#   GITHUB_TOKEN     only needed if the repository is private
#
# Re-running is safe: it updates the code and keeps data/, .venv, hf_cache and musicrec.env.
set -euo pipefail

REPO="sivakumar1409/moode-music-recommender"
REF="${MUSICREC_REF:-}"

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo:  curl -fsSL <url> | sudo bash -s -- [install options]" >&2; exit 1; }
USER_NAME="${SUDO_USER:-}"
for ((i=1; i<=$#; i++)); do [ "${!i}" = "--user" ] && { j=$((i+1)); USER_NAME="${!j}"; }; done
[ -n "$USER_NAME" ] && [ "$USER_NAME" != "root" ] || { echo "Run it with sudo from your normal user (not root), or add: --user NAME" >&2; exit 1; }
HOME_DIR="$(getent passwd "$USER_NAME" | cut -d: -f6)"
[ -d "$HOME_DIR" ] || { echo "no home folder for user $USER_NAME" >&2; exit 1; }
DEST="${MUSICREC_DIR:-$HOME_DIR/music-recommender}"

command -v curl >/dev/null || { apt-get update -qq && apt-get install -y -qq curl ca-certificates; }
command -v tar  >/dev/null || { echo "tar is missing" >&2; exit 1; }

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
if [ -z "$REF" ]; then                       # the newest release (a Release, or else the highest vX.Y.Z tag), not whatever is on main
  REF="$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null | grep -o '"tag_name": *"[^"]*"' | head -1 | cut -d'"' -f4 || true)"
  [ -n "$REF" ] || REF="$(curl -fsSL "https://api.github.com/repos/$REPO/tags?per_page=100" 2>/dev/null | grep -o '"name": *"v[0-9][0-9.]*"' | cut -d'"' -f4 | sort -V | tail -1 || true)"
  [ -n "$REF" ] || { REF=main; echo "No release has been published yet: using the main branch."; }
fi
URL="https://codeload.github.com/$REPO/tar.gz/$REF"
AUTH=(); [ -n "${GITHUB_TOKEN:-}" ] && AUTH=(-H "Authorization: Bearer $GITHUB_TOKEN")
echo "Downloading $REPO ($REF) ..."
if ! curl -fsSL "${AUTH[@]}" "$URL" -o "$TMP/src.tgz"; then
  echo "Download failed. If the repository is private, set GITHUB_TOKEN (a token with read access) and retry:" >&2
  echo "  curl -fsSL -H \"Authorization: Bearer \$GITHUB_TOKEN\" https://raw.githubusercontent.com/$REPO/$REF/bootstrap.sh | sudo GITHUB_TOKEN=\$GITHUB_TOKEN bash -s -- ..." >&2
  exit 1
fi

mkdir -p "$DEST"
tar -xzf "$TMP/src.tgz" -C "$DEST" --strip-components=1   # overwrites code only; data/ .venv etc. are not in the archive
chown -R "$USER_NAME" "$DEST"
echo "Code is in $DEST (version $(head -1 "$DEST/VERSION" 2>/dev/null || echo unknown))"

cd "$DEST"
exec bash install.sh --user "$USER_NAME" "$@"
