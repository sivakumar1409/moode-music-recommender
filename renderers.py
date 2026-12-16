"""Which of moOde's renderers (AirPlay, Spotify Connect, Bluetooth, ...) is streaming right now, and how to
disconnect it.

moOde keeps an "active" flag per renderer in its settings database (cfg_system); its own page draws the
"Renderer Active" overlay from them. Reading them needs no privileges beyond read access to that file.
Disconnecting uses moOde's own call, the one behind the overlay's Disconnect button
(POST command/renderer.php?cmd=disconnect_renderer, job=<service>): it restarts that renderer's service, which
ends the phone's session, and moOde resumes its own playback afterwards if its settings say so.

Only these are offered a Disconnect: AirPlay, Spotify Connect, Qobuz Connect (restart the service), Bluetooth (moOde's
bt_disconnect job: the paired device is disconnected, not unpaired) and RoonBridge (rbrestart). For Squeezelite,
Plexamp and the multiroom receiver the same call switches the service off for good, which is not something to do from
a button here.
"""
import logging
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("musicrec.renderers")

DB = os.environ.get("MUSICREC_MOODE_DB", "/var/local/www/db/moode-sqlite3.db")
CACHE_SECONDS = 1.0

# (flag in moOde's cfg_system, kind, name shown, job for Disconnect or None when it cannot be offered here)
KINDS = [
    ("aplactive", "airplay", "AirPlay", "airplaysvc"),
    ("spotactive", "spotify", "Spotify Connect", "spotifysvc"),
    ("qbzactive", "qobuz", "Qobuz Connect", "qobuzsvc"),
    ("btactive", "bluetooth", "Bluetooth", "bt_disconnect"),        # moOde's own job: disconnects the device (not 'btsvc', which renames it)
    ("rbactive", "roonbridge", "RoonBridge", "rbrestart"),          # restarts RoonBridge and resumes MPD if moOde is set to
    ("slactive", "squeezelite", "Squeezelite", None),
    ("paactive", "plexamp", "Plexamp", None),
    ("inpactive", "input", "Audio input", None),
    ("rxactive", "multiroom", "Multiroom receiver", None),
]
BY_KIND = {k[1]: k for k in KINDS}
INACTIVE = {"active": False}


class DisconnectError(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


class Renderers:
    def __init__(self, db=None, base_url=None, ttl=CACHE_SECONDS):
        self.db = db or DB
        self.base_url = (base_url or "").rstrip("/")
        self.ttl = ttl
        self.lock = threading.Lock()
        self._at, self._val = 0.0, dict(INACTIVE)
        self.known = None                    # None: not asked yet, False: moOde's database cannot be read
        self._warned = False

    def _read(self):
        flags = [k[0] for k in KINDS]
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=1.0)
        try:
            rows = con.execute("SELECT param, value FROM cfg_system WHERE param IN (%s)" % ",".join("?" * len(flags)),
                               flags).fetchall()
        finally:
            con.close()
        return {p: str(v).strip() for p, v in rows}

    def status(self, fresh=False):
        """{"active": False} or {"active": True, "kind", "name", "can_disconnect"}. Never raises."""
        with self.lock:
            now = time.time()
            if not fresh and now - self._at < self.ttl:
                return dict(self._val)
            try:
                flags = self._read()
                self.known, self._warned = True, False
                val = dict(INACTIVE)
                for flag, kind, name, job in KINDS:
                    if flags.get(flag) == "1":
                        val = {"active": True, "kind": kind, "name": name, "can_disconnect": job is not None}
                        break
            except (sqlite3.Error, OSError) as e:
                self.known = False
                if not self._warned:
                    log.info("moOde's renderer flags cannot be read (%s): the renderer card stays off", e)
                    self._warned = True
                val = dict(INACTIVE)
            self._at, self._val = now, val
            return dict(val)

    def active(self):
        return bool(self.status().get("active"))

    def disconnect(self, kind):
        """Ask moOde to disconnect the renderer `kind`. Returns on success; raises DisconnectError otherwise."""
        info = BY_KIND.get(kind)
        if info is None or info[3] is None:
            raise DisconnectError("That renderer cannot be disconnected from here.", 400)
        if not self.base_url:
            raise DisconnectError("moOde's address is not known.", 503)
        url = self.base_url + "/command/renderer.php?cmd=disconnect_renderer"
        data = urllib.parse.urlencode({"job": info[3]}).encode()
        req = urllib.request.Request(url, data, {"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=6) as r:
                body = r.read(300).decode("utf-8", "replace")
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise DisconnectError(f"moOde did not answer ({e})", 503)
        if "busy" in body:
            raise DisconnectError("moOde is busy with another job. Try again in a moment.", 409)
        if "submitted" not in body:
            raise DisconnectError("moOde did not accept the request.", 502)
        log.info("disconnect requested: %s (job %s)", info[2], info[3])
        with self.lock:
            self._at = 0.0                   # the next look is a fresh one
