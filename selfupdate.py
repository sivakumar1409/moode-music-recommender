"""The web page's "Update now": what version is installed, which release is newest on GitHub, and starting the update.

Updates follow releases (git tags vMAJOR.MINOR.PATCH, see versioning.py and release.sh), never the state of a branch.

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
from pathlib import Path

import config
import versioning

ROOT = Path(__file__).resolve().parent
UNIT = "musicrec-selfupdate.service"
SYSTEMCTL = os.path.realpath(shutil.which("systemctl")) if shutil.which("systemctl") else None
VERSION_FILE = ROOT / "VERSION"
CACHE_OK, CACHE_ERR = 600, 60                 # seconds: GitHub allows 60 anonymous lookups an hour
_cache = {"at": 0.0, "val": None}


def state_file():
    return config.DATA / "selfupdate.json"


def _read_json(path):
    try:
        v = json.loads(Path(path).read_text())
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def installed():
    """The installed version ('1.2.0', the number in the VERSION file), or None (installed before version numbers existed)."""
    return versioning.read(VERSION_FILE)


def latest(force=False):
    """The newest release on GitHub: {'tag', 'version', 'notes', 'date', 'url'} or {'error': ...}. Cached."""
    ttl = CACHE_OK if (_cache["val"] and "error" not in _cache["val"]) else CACHE_ERR
    if not force and _cache["val"] is not None and time.time() - _cache["at"] < ttl:
        return _cache["val"]
    val = versioning.latest()
    _cache.update(at=time.time(), val=val)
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
    new = lat.get("version") if lat else None
    return {
        "installed": inst,                                   # '1.2.0', or None when this copy has no version number yet
        "latest": lat,
        "update_available": None if not new else (True if inst is None else versioning.is_newer(new, inst)),
        "running": bool(last and "ok" not in last),
        "last": last,
        "now": time.time(),                                  # this machine's clock, so the page judges how old "last" is without trusting its own clock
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
