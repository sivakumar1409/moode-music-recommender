#!/usr/bin/env python3
"""Your saved moOde playlists as a taste signal.

A playlist is something you built on purpose, so its songs say "I like these" much sooner than the play log can.
This module only READS them (MPD: listplaylists, listplaylistinfo) and remembers which ones you let count, in
data/playlists.json. How the songs are used is in taste.py.

  * radio streams and anything that is not in the library are left out (they say nothing about your taste)
  * a song twice in one playlist counts once
  * "Default Playlist" and copies called "... (old)" start switched off; every other playlist starts on.
    Whatever you choose on the Recommender page wins, and is kept.
"""
import json
import logging
import threading
import time

import config

log = logging.getLogger("musicrec.playlists")
CHOICES_FILE = "playlists.json"
TTL = 120.0                                  # seconds between reads from MPD


def default_on(name):
    n = (name or "").strip().lower()
    return not (n == "default playlist" or n.endswith("(old)"))


def load_choices():
    try:
        d = json.loads((config.DATA / CHOICES_FILE).read_text())
        return {str(k): bool(v) for k, v in (d.get("on") or {}).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def save_choice(name, on):
    d = load_choices()
    d[name] = bool(on)
    config.DATA.mkdir(parents=True, exist_ok=True)
    (config.DATA / CHOICES_FILE).write_text(json.dumps({"on": d}, indent=1, ensure_ascii=False))


def is_on(name, choices=None):
    choices = load_choices() if choices is None else choices
    return choices.get(name, default_on(name))


class Source:
    """Reads the playlists from MPD, at most once per TTL; keeps the last good answer if MPD is busy or away.
    get() -> {name: {"rel": [library rel_paths, no duplicates], "entries": all entries, "streams": radio URLs}}"""

    def __init__(self, host, port, password, pathmap, ttl=TTL):
        self.host, self.port, self.password, self.pathmap, self.ttl = host, port, password, pathmap, ttl
        self.data, self.at, self.ok = None, 0.0, False
        self.lock = threading.Lock()

    def fetch(self):
        from mpd import MPDClient
        c = MPDClient()
        c.timeout = 10
        c.connect(self.host, int(self.port))
        try:
            if self.password:
                c.password(self.password)
            out = {}
            for p in c.listplaylists():
                name = p.get("playlist")
                if not name:
                    continue
                rel, seen, streams, entries = [], set(), 0, 0
                for it in c.listplaylistinfo(name):
                    uri = it.get("file") or ""
                    entries += 1
                    if "://" in uri:
                        streams += 1
                        continue
                    r = self.pathmap.to_rel(uri)
                    if r and r not in seen:
                        seen.add(r)
                        rel.append(r)
                out[name] = {"rel": rel, "entries": entries, "streams": streams}
            return out
        finally:
            try:
                c.disconnect()
            except Exception:
                pass

    def get(self, force=False):
        with self.lock:
            if force or self.data is None or time.time() - self.at > self.ttl:
                try:
                    self.data, self.ok = self.fetch(), True
                except Exception as e:                    # MPD away or busy: keep what we had
                    if self.ok or self.data is None:
                        log.warning("playlists not read: %s", e)
                    self.ok = False
                    self.data = self.data if self.data is not None else {}
                self.at = time.time()
            return self.data

    def peek(self):
        """What was read last, without touching MPD."""
        return self.data
