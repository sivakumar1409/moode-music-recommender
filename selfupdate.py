"""The web page's "Update now": what is installed, what is new on GitHub, and starting the update.

The update itself is deploy/selfupdate.sh, run as root by the musicrec-selfupdate service (this program only asks systemd to
start that one service, through a sudo rule install.sh adds). That script downloads the code, checks it, backs up the old
code, installs, waits for the app to answer again, and puts the old code back if anything goes wrong. It writes its progress
to data/selfupdate.json, which is what this module reads.
"""
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import config

REPO = "sivakumar1409/moode-music-recommender"
ROOT = Path(__file__).resolve().parent
UNIT = "musicrec-selfupdate.service"
SYSTEMCTL = os.path.realpath(shutil.which("systemctl")) if shutil.which("systemctl") else None
VERSION_FILE = ROOT / "VERSION"
CACHE_OK, CACHE_ERR = 600, 60                 # seconds: GitHub allows 60 anonymous lookups an hour
_cache = {"at": 0.0, "ref": None, "val": None}


def state_file():
    return config.DATA / "selfupdate.json"


def update_ref():
    return os.environ.get("MUSICREC_UPDATE_REF", "").strip() or "main"


def _read_json(path):
    try:
        v = json.loads(Path(path).read_text())
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def installed():
    """{'sha', 'ref', 'at'} of what is installed, or None (installed before the updater existed)."""
    v = _read_json(VERSION_FILE)
    return v if v and v.get("sha") else None


def latest(force=False):
    """The newest commit on the update branch: {'sha', 'message', 'date', 'ref'} or {'error': ...}. Cached."""
    ref = update_ref()
    ttl = CACHE_OK if (_cache["val"] and "error" not in _cache["val"]) else CACHE_ERR
    if not force and _cache["ref"] == ref and _cache["val"] is not None and time.time() - _cache["at"] < ttl:
        return _cache["val"]
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/commits/{ref}",
                                     headers={"User-Agent": "musicrec", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=8) as r:
            j = json.loads(r.read())
        c = j.get("commit", {})
        val = {"sha": j["sha"], "message": (c.get("message") or "").split("\n")[0][:120],
               "date": (c.get("committer") or {}).get("date", ""), "ref": ref}
    except urllib.error.HTTPError as e:
        val = {"error": "GitHub has no branch or tag called '%s'" % ref if e.code == 404 else
               "GitHub is limiting lookups for now, try again later" if e.code in (403, 429) else f"GitHub answered {e.code}"}
    except (OSError, ValueError, KeyError) as e:
        val = {"error": "could not reach GitHub: " + str(e)[:80]}
    _cache.update(at=time.time(), ref=ref, val=val)
    return val


def last_run():
    """What the updater last wrote: {'phase', 'message', 'ok'?, 'started', 'from', 'to', ...} or None."""
    st = _read_json(state_file())
    if st:
        if "ok" not in st and time.time() - st.get("updated", 0) > 3600:        # a run that died: do not show it as running
            st["ok"], st["phase"], st["message"] = False, "failed", "The last update stopped without finishing."
    return st


def status(refresh=False):
    inst, lat, last = installed(), latest(force=refresh), last_run()
    sha_new = lat.get("sha") if lat else None
    return {
        "ref": update_ref(),
        "installed": inst,
        "latest": lat,
        "update_available": None if (inst is None or not sha_new) else inst["sha"] != sha_new,
        "other_branch": bool(inst and inst.get("ref") and inst["ref"] != update_ref()),
        "running": bool(last and "ok" not in last),
        "last": last,
        "supported": bool(SYSTEMCTL) and os.path.isdir("/run/systemd/system"),
    }


def start(embedder_running=False):
    """Ask systemd to start the update service. (ok, message)."""
    if not (SYSTEMCTL and os.path.isdir("/run/systemd/system")):
        return False, "Updating from the page needs the Raspberry Pi service setup (systemd). Run the installer command instead."
    if embedder_running:
        return False, "The embedder is running. Stop it (or wait until it finishes) and then update."
    last = last_run()
    if last and "ok" not in last:
        return False, "An update is already running."
    try:
        rc = subprocess.run(["sudo", "-n", SYSTEMCTL, "start", "--no-block", UNIT], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"Could not start the update: {e}"
    if rc.returncode != 0:
        return False, ("Could not start the update service. It is installed by install.sh: run the installer command once more "
                       "(after that the button works).")
    return True, "Update started."
