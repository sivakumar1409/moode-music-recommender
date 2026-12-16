#!/usr/bin/env bash
# Make a release: bump VERSION, date the changelog, commit, tag vX.Y.Z (and optionally push and publish on GitHub).
#
#   ./release.sh patch|minor|major     next number from the current VERSION
#   ./release.sh 1.4.0                 an exact number
#   options:  --push            push the commit and the tag, and create the GitHub Release (needs the gh tool) after you confirm
#             --skip-tests      do not run the test suites first
#             --allow-branch    release from a branch other than main (for a trial; installed copies follow tags, not branches)
#
# Notes for the release come from the "## Unreleased" section of CHANGELOG.md, which must not be empty.
# Installed copies are offered the newest release only (web page "Update now"); pushing to main alone changes nothing for them.
set -euo pipefail
cd "$(dirname "$0")"

BUMP=""; PUSH=0; TESTS=1; ANYBRANCH=0
for a in "$@"; do
  case "$a" in
    --push) PUSH=1 ;; --skip-tests) TESTS=0 ;; --allow-branch) ANYBRANCH=1 ;;
    -h|--help) sed -n 2,12p "$0"; exit 0 ;;
    *) BUMP="$a" ;;
  esac
done
[ -n "$BUMP" ] || { sed -n 2,12p "$0"; exit 1; }

CUR="$(head -1 VERSION | tr -d ' \r')"
echo "$CUR" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || { echo "VERSION must hold MAJOR.MINOR.PATCH, found: $CUR" >&2; exit 1; }
IFS=. read -r MA MI PA <<< "$CUR"
case "$BUMP" in
  patch) NEW="$MA.$MI.$((PA+1))" ;;
  minor) NEW="$MA.$((MI+1)).0" ;;
  major) NEW="$((MA+1)).0.0" ;;
  *) echo "$BUMP" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || { echo "give patch, minor, major or a number like 1.4.0" >&2; exit 1; }; NEW="$BUMP" ;;
esac
# the number in VERSION may be released as it is when it has no tag yet (the first release); otherwise it must be newer
if [ "$NEW" = "$CUR" ] && ! git rev-parse -q --verify "refs/tags/v$NEW" >/dev/null; then :
else python3 versioning.py cmp "$NEW" "$CUR" | grep -qx 1 || { echo "$NEW is not newer than $CUR" >&2; exit 1; }; fi

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
[ "$BRANCH" = main ] || [ "$ANYBRANCH" = 1 ] || { echo "Releases are made from main (you are on $BRANCH). Merge first, or use --allow-branch." >&2; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "There are uncommitted changes. Commit or stash them first." >&2; git status --short >&2; exit 1; }
git rev-parse -q --verify "refs/tags/v$NEW" >/dev/null && { echo "The tag v$NEW already exists." >&2; exit 1; }

# the notes: everything under "## Unreleased" up to the next "## "
NOTES="$(awk '/^## Unreleased/{f=1;next} /^## /{f=0} f' CHANGELOG.md | sed -e :a -e '/^\n*$/{$d;N;ba' -e '}')"
[ -n "$(echo "$NOTES" | tr -d '[:space:]')" ] || { echo "CHANGELOG.md has nothing under '## Unreleased'. Write what changed first." >&2; exit 1; }

if [ "$TESTS" = 1 ]; then
  echo "Running the tests ..."
  export MUSICREC_DATA="$PWD/data" MUSICREC_AUTO_DRIVES=0
  for t in test_selfupdate test_release test_app test_player test_update_playback test_sysmon test_covers test_starter test_renderers; do
    python3 "tests/$t.py" >/tmp/release-$t.log 2>&1 || { echo "FAILED: tests/$t.py (see /tmp/release-$t.log). Nothing was changed." >&2; exit 1; }
    echo "  ok  $t"
  done
fi

echo "Releasing $CUR -> $NEW"
printf '%s\n' "$NEW" > VERSION
python3 - "$NEW" <<'PY'
import datetime, sys
v = sys.argv[1]
t = open("CHANGELOG.md", encoding="utf-8").read()
t = t.replace("## Unreleased", "## Unreleased\n\n## %s - %s" % (v, datetime.date.today().isoformat()), 1)
open("CHANGELOG.md", "w", encoding="utf-8").write(t)
PY
git add VERSION CHANGELOG.md
git commit -qm "Release $NEW"
git tag -a "v$NEW" -m "Listen Deeper / Deeper moOde $NEW"
echo "Committed and tagged v$NEW."

if [ "$PUSH" = 1 ]; then
  read -r -p "Push $BRANCH and v$NEW to GitHub now? [y/N] " yn
  [ "$yn" = y ] || [ "$yn" = Y ] || { echo "Not pushed. Later:  git push origin $BRANCH v$NEW"; exit 0; }
  git push origin "$BRANCH" "v$NEW"
  if command -v gh >/dev/null; then
    printf '%s\n' "$NOTES" > /tmp/release-notes.md
    gh release create "v$NEW" --title "$NEW" --notes-file /tmp/release-notes.md --latest && echo "GitHub Release published."
  else
    echo "Pushed the tag. (Install the gh tool, or write the notes on GitHub, to add a Release page; the tag alone is enough for updates.)"
  fi
else
  echo "To publish:  git push origin $BRANCH v$NEW"
fi
