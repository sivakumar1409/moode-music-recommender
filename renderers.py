"""Which of moOde's renderers (AirPlay, Spotify Connect, Bluetooth, ...) is streaming right now.

moOde keeps an "active" flag per renderer in its settings database (cfg_system); its own page draws the
"Renderer Active" overlay from them. Reading them needs no privileges beyond read access to that file, and the
database is never written. The control page uses this to say what is streaming and to lock itself meanwhile: while
a phone or computer streams, playback and volume are controlled on that device, and moOde fixes its own volume.
"""
import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("musicrec.renderers")

DB = os.environ.get("MUSICREC_MOODE_DB", "/var/local/www/db/moode-sqlite3.db")
CACHE_SECONDS = 1.0

# (flag in moOde's cfg_system, kind, name shown)
KINDS = [
    ("aplactive", "airplay", "AirPlay"),
    ("spotactive", "spotify", "Spotify Connect"),
    ("qbzactive", "qobuz", "Qobuz Connect"),
    ("btactive", "bluetooth", "Bluetooth"),
    ("rbactive", "roonbridge", "RoonBridge"),
    ("slactive", "squeezelite", "Squeezelite"),
    ("paactive", "plexamp", "Plexamp"),
    ("inpactive", "input", "Audio input"),
    ("rxactive", "multiroom", "Multiroom receiver"),
]
INACTIVE = {"active": False}


class Renderers:
    def __init__(self, db=None, ttl=CACHE_SECONDS):
        self.db = db or DB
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
        """{"active": False} or {"active": True, "kind", "name"}. Never raises."""
        with self.lock:
            now = time.time()
            if not fresh and now - self._at < self.ttl:
                return dict(self._val)
            try:
                flags = self._read()
                self.known, self._warned = True, False
                val = dict(INACTIVE)
                for flag, kind, name in KINDS:
                    if flags.get(flag) == "1":
                        val = {"active": True, "kind": kind, "name": name}
                        break
            except (sqlite3.Error, OSError) as e:
                self.known = False
                if not self._warned:
                    log.info("moOde's renderer flags cannot be read (%s): the renderer banner stays off", e)
                    self._warned = True
                val = dict(INACTIVE)
            self._at, self._val = now, val
            return dict(val)

    def active(self):
        return bool(self.status().get("active"))
