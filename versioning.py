"""Version numbers (semantic versioning, MAJOR.MINOR.PATCH) and finding the newest release on GitHub.

The installed version is the number in the VERSION file (one line, for example 1.2.0). A release is a git tag vMAJOR.MINOR.PATCH
(optionally with a GitHub Release carrying the notes). Standard library only: deploy/selfupdate.sh runs this file with the
system Python, before the project's own environment is involved.

  python3 versioning.py latest          print the newest release tag (exit 1 and a message on stderr if none / unreachable)
  python3 versioning.py cmp A B         print -1, 0 or 1 (A older than, same as, newer than B)
  python3 versioning.py read FILE       print the version in FILE, or nothing if it has none
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

REPO = "sivakumar1409/moode-music-recommender"
API = os.environ.get("MUSICREC_UPDATE_API", "https://api.github.com").rstrip("/")
_SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")


def parse(s):
    """'v1.2.3' / '1.2.3-beta.1' -> (1, 2, 3, 'beta.1'), or None when it is not a version number."""
    m = _SEMVER.match((s or "").strip())
    return (int(m[1]), int(m[2]), int(m[3]), m[4] or "") if m else None


def key(s):
    """Sort key: numbers first; a pre-release (1.2.0-beta) sorts before its release (1.2.0)."""
    p = parse(s)
    return None if p is None else (p[0], p[1], p[2], p[3] == "", p[3])


def compare(a, b):
    ka, kb = key(a), key(b)
    if ka is None or kb is None:
        raise ValueError("not a version number: %r" % (a if ka is None else b))
    return (ka > kb) - (ka < kb)


def is_newer(a, b):
    """True when version a is newer than version b."""
    return compare(a, b) > 0


def read(path):
    """The version written in a VERSION file ('1.2.0'), or None (missing, empty, or the old JSON format of earlier installs)."""
    try:
        text = open(path, encoding="utf-8").read().strip()
    except OSError:
        return None
    p = parse(text.split("\n")[0]) if text else None
    return "%d.%d.%d%s" % (p[0], p[1], p[2], "-" + p[3] if p[3] else "") if p else None


def _get(path):
    req = urllib.request.Request(API + path, headers={"User-Agent": "musicrec", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read())


def latest():
    """The newest published release: {'tag', 'version', 'notes', 'date', 'url'} or {'error': text}.

    A GitHub Release marked latest wins (pre-releases and drafts are never offered); if the repository has only plain tags,
    the highest vMAJOR.MINOR.PATCH tag is used."""
    try:
        try:
            j = _get(f"/repos/{REPO}/releases/latest")
            if parse(j.get("tag_name", "")):
                return {"tag": j["tag_name"], "version": read_ver(j["tag_name"]), "notes": (j.get("body") or "").strip()[:2000],
                        "date": j.get("published_at") or "", "url": j.get("html_url") or ""}
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
        tags = [t["name"] for t in _get(f"/repos/{REPO}/tags?per_page=100") if parse(t.get("name", "")) and not parse(t["name"])[3]]
        if not tags:
            return {"error": "No release has been published yet."}
        best = max(tags, key=key)
        return {"tag": best, "version": read_ver(best), "notes": "", "date": "", "url": f"https://github.com/{REPO}/releases/tag/{best}"}
    except urllib.error.HTTPError as e:
        return {"error": "GitHub is limiting lookups for now, try again later" if e.code in (403, 429) else f"GitHub answered {e.code}"}
    except (OSError, ValueError, KeyError, TypeError) as e:
        return {"error": "could not reach GitHub: " + str(e)[:80]}


def read_ver(tag):
    p = parse(tag)
    return "%d.%d.%d%s" % (p[0], p[1], p[2], "-" + p[3] if p[3] else "")


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "latest":
        r = latest()
        if "error" in r:
            print(r["error"], file=sys.stderr)
            return 1
        print(r["tag"])
        return 0
    if cmd == "cmp" and len(argv) == 4:
        try:
            print(compare(argv[2], argv[3]))
            return 0
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
    if cmd == "read" and len(argv) == 3:
        print(read(argv[2]) or "")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
