#!/usr/bin/env python3
"""moOde helper: always on (inside musicrec_app.py, or on its own with this file). Watches the player and keeps the next songs queued.

Rule (the queue is never more than two songs ahead of the one playing):
  * upcoming = songs in the queue after the one that is playing
  * if upcoming < 2, ask the recommendation server for the next song(s) and append them
  So when the second-last song of the queue starts playing, one more is added; when you skip, the song after
  it is already queued. Songs you queue yourself count too: nothing is added while you still have 2 or more
  queued. Radio streams and files outside the library are left alone.

It also records every play to data/plays.sqlite (finished or skipped), which the learning step will use later.

Settings (environment): MPD_HOST, MPD_PORT (6600), MPD_PASSWORD, MPD_PREFIX (see below), MUSICREC_SERVER
(http://127.0.0.1:8780), MUSICREC_QUEUE_AHEAD (2), MUSICREC_POLL_SECONDS (2).
MPD_PREFIX is the player's name for the library folder: if the library is shown in moOde as NAS/Music/..., it is
"NAS/Music". A song's player path is MPD_PREFIX + "/" + its path inside the library.
If the player's folders are laid out differently from this library (for example the player lists albums flat
under NAS/Nas/<album>/<song> while this library nests them), set MPD_PREFIX=@leaf: songs are then matched by
their album folder name and file name instead of the full path.
"""
import argparse
import collections
import json
import logging
import os
import sqlite3
import time
import unicodedata
import urllib.error
import urllib.request

from mpd import CommandError, MPDClient, MPDError

import config
import taste

log = logging.getLogger("musicrec.helper")
FINISHED_MARGIN = 8.0     # a song that stopped within this many seconds of its end counts as finished
HISTORY = 20              # songs of listening history sent along as context


def uri_to_rel(uri, prefix):
    if not uri:
        return None
    if not prefix:
        return uri
    return uri[len(prefix) + 1:] if uri.startswith(prefix + "/") else None


def rel_to_uri(rel, prefix):
    return f"{prefix}/{rel}" if prefix else rel


def _leaf_key(path):
    """(album folder, file name), lower case, so layouts that differ above the album folder still match."""
    parts = unicodedata.normalize("NFC", path).replace("\\", "/").split("/")
    return (parts[-2].lower() if len(parts) > 1 else "", parts[-1].lower())


class LeafMap:
    """Match library songs and player songs by (album folder, file name) when the full paths differ."""
    REFRESH = 600

    def __init__(self):
        db = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True)
        self.rel_by_key = {}
        for (rel,) in db.execute("SELECT rel_path FROM tracks ORDER BY rel_path"):
            self.rel_by_key.setdefault(_leaf_key(rel), rel)
        db.close()
        self.uri_by_key, self.loaded = {}, 0.0

    def to_rel(self, uri):
        return self.rel_by_key.get(_leaf_key(uri)) if uri and "://" not in uri else None

    def to_uri(self, rel, client):
        key = _leaf_key(rel)
        if key not in self.uri_by_key and time.time() - self.loaded > self.REFRESH:
            old, client.timeout = client.timeout, 120
            try:
                self.uri_by_key = {}
                for e in client.listall():
                    if "file" in e:
                        self.uri_by_key.setdefault(_leaf_key(e["file"]), e["file"])
                self.loaded = time.time()
                log.info("indexed %d songs in the player", len(self.uri_by_key))
            finally:
                client.timeout = old
        return self.uri_by_key.get(key)


def num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def elapsed_duration(st):
    elapsed, duration = num(st.get("elapsed"), -1), num(st.get("duration"), -1)
    if (elapsed < 0 or duration < 0) and ":" in str(st.get("time", "")):     # older MPD: "elapsed:total"
        e, d = str(st["time"]).split(":")[:2]
        elapsed, duration = num(e), num(d)
    return max(elapsed, 0.0), max(duration, 0.0)


class PlayLog:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS plays(
            id INTEGER PRIMARY KEY, started REAL, rel_path TEXT, added_by TEXT, prev_rel_path TEXT,
            duration REAL, played REAL, outcome TEXT, hour INTEGER, weekday INTEGER)""")
        self.db.commit()

    def start(self, rel, added_by, prev):
        lt = time.localtime()
        cur = self.db.execute("INSERT INTO plays(started, rel_path, added_by, prev_rel_path, hour, weekday) "
                              "VALUES(?,?,?,?,?,?)", (time.time(), rel, added_by, prev, lt.tm_hour, lt.tm_wday))
        self.db.commit()
        return cur.lastrowid

    def finish(self, row, played, duration, outcome):
        self.db.execute("UPDATE plays SET played=?, duration=?, outcome=? WHERE id=?", (played, duration, outcome, row))
        self.db.commit()


class Helper:
    def __init__(self, a, suggest=None, on_play=None, nearest=None):
        """suggest(context, k, exclude) -> (http status, body): ask an in-process recommender directly instead of
        over HTTP (that is how the all-in-one program, musicrec_app.py, runs it).
        on_play(): called after every finished or skipped song, so the recommender learns from it at once.
        nearest(rel, candidates) -> the candidates that sound closest to rel (used to swap out queued songs that
        are too like one you just skipped)."""
        self.suggest, self.on_play, self.nearest = suggest, on_play, nearest
        self.skipped = collections.deque(maxlen=60)        # songs you skipped early this session: never queued again
        self.just_skipped = None
        self.status_text = "starting"
        self.host, self.port, self.password = a.mpd_host, a.mpd_port, a.mpd_password
        self.prefix = (a.mpd_prefix or "").strip("/")
        self.leaf = LeafMap() if self.prefix == "@leaf" else None
        self.server = (getattr(a, "server", "") or "").rstrip("/")
        self.ahead, self.poll = a.ahead, a.poll
        self.playlog = PlayLog(config.DATA / "plays.sqlite")
        self.c = None
        self.cur = None                                  # the song being tracked for the play log
        self.history = collections.deque(maxlen=HISTORY) # library songs played recently, oldest first
        self.added_ids = collections.deque(maxlen=200)   # MPD song ids that WE queued
        self.retry_after = 0.0
        self.warned = set()

    def to_rel(self, uri):
        return self.leaf.to_rel(uri) if self.leaf else uri_to_rel(uri, self.prefix)

    def to_uri(self, rel):
        return self.leaf.to_uri(rel, self.c) if self.leaf else rel_to_uri(rel, self.prefix)

    # ---- connection -------------------------------------------------------------------------------------
    def connect(self):
        c = MPDClient()
        c.timeout = 10
        c.connect(self.host, self.port)
        if self.password:
            c.password(self.password)
        self.c = c
        self.status_text = "connected"
        log.info("connected to MPD at %s:%d (library prefix '%s')", self.host, self.port, self.prefix)

    def disconnect(self):
        try:
            self.c.disconnect()
        except Exception:
            pass
        self.c = None

    def warn_once(self, key, msg, *args):
        if key not in self.warned:
            self.warned.add(key)
            log.warning(msg, *args)

    # ---- main loop --------------------------------------------------------------------------------------
    def run(self):
        backoff = 2
        while True:
            try:
                self.connect()
                backoff = 2
                while True:
                    self.tick()
                    time.sleep(self.poll)
            except (MPDError, OSError) as e:
                self.status_text = f"waiting for MPD ({e})"
                log.warning("lost contact with MPD (%s); retrying in %ds", e, backoff)
                self.disconnect()
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)

    def tick(self):
        st = self.c.status()
        state = st.get("state")
        playing = state in ("play", "pause") and st.get("songid") is not None
        self.track_playback(st, playing)
        if playing:
            self.ensure_ahead(st)

    # ---- play log ---------------------------------------------------------------------------------------
    def track_playback(self, st, playing):
        elapsed, duration = elapsed_duration(st)
        if playing and self.cur and self.cur["songid"] == st["songid"]:
            self.cur["elapsed"], self.cur["duration"] = elapsed, duration or self.cur["duration"]
            return
        if self.cur:                                     # the song changed or playback stopped
            c = self.cur
            near_end = c["duration"] > 0 and c["elapsed"] >= c["duration"] - FINISHED_MARGIN
            outcome = "finished" if near_end else ("skipped" if playing else "stopped")
            self.playlog.finish(c["row"], c["elapsed"], c["duration"], outcome)
            if outcome == "skipped" and taste.is_early_skip(c["elapsed"], c["duration"]):
                self.skipped.append(c["rel"])              # a song you rejected must not steer what comes next
                self.just_skipped = c["rel"]
            else:
                self.history.append(c["rel"])
            if outcome in ("finished", "skipped") and self.on_play:
                try:
                    self.on_play()
                except Exception as e:
                    log.warning("learning update failed: %s", e)
            self.cur = None
        if playing:
            song = self.c.currentsong()
            rel = self.to_rel(song.get("file"))
            if rel is None:                              # radio or a file outside the library
                self.cur = None
                return
            by = "recommender" if st["songid"] in self.added_ids else "other"
            prev = self.history[-1] if self.history else None
            row = self.playlog.start(rel, by, prev)
            self.cur = {"songid": st["songid"], "rel": rel, "row": row, "elapsed": elapsed, "duration": duration}

    # ---- keep the queue topped up -----------------------------------------------------------------------
    def ensure_ahead(self, st):
        if st.get("random") == "1":
            return self.warn_once("random", "MPD random mode is on, so the queue order is not predictable; "
                                            "not adding songs while it is on")
        if "song" not in st or time.time() < self.retry_after:
            return
        if self.just_skipped and self.nearest:
            self.replace_similar(st)
            st = self.c.status()
        self.just_skipped = None
        if "song" not in st:
            return
        pos, length = int(st["song"]), int(st["playlistlength"])
        need = self.ahead - (length - pos - 1)
        if need <= 0:
            return
        entries = self.c.playlistinfo(f"{max(0, pos - 15)}:{length}")
        skipped = set(self.skipped)
        queue_rels = [r for r in (self.to_rel(e.get("file")) for e in entries) if r and r not in skipped]
        if not queue_rels:
            return self.warn_once("foreign", "the playing queue has no library songs (radio or other source); "
                                             "leaving it alone")
        context = [r for r in self.history if r not in queue_rels] + queue_rels
        exclude = list(skipped)
        for _ in range(need):
            rel = self.add_one(context, exclude)
            if rel is None:
                self.retry_after = max(self.retry_after, time.time() + 30)
                return
            context.append(rel)

    def replace_similar(self, st):
        """You just skipped a song: take out (at most 2) songs WE queued that sound very like it. The normal top-up
        then fills the gaps, and the learning has already moved the skipped song's neighbours down."""
        skipped, self.just_skipped = self.just_skipped, None
        pos, length = int(st.get("song", -1)), int(st.get("playlistlength", 0))
        if pos < 0 or pos + 1 >= length:
            return
        ours = {}
        for e in self.c.playlistinfo(f"{pos + 1}:{length}"):
            rel = self.to_rel(e.get("file"))
            if rel and e.get("id") in {str(i) for i in self.added_ids}:
                ours[rel] = e["id"]
        for rel in self.nearest(skipped, list(ours))[:2]:
            try:
                self.c.deleteid(ours[rel])
                log.info("took out a queued song too like the one you skipped: %s", rel.rsplit("/", 1)[-1])
            except (CommandError, MPDError) as e:
                log.warning("could not remove a queued song: %s", e)

    def ask(self, context, exclude):
        if self.suggest is not None:
            code, out = self.suggest(context, 1, exclude)
            if code == 200:
                return out["tracks"]
            log.warning("recommender said %s: %s", code, out.get("message") or out.get("error"))
            if code == 503:                              # no embeddings yet: do not nag every few seconds
                self.retry_after = time.time() + 120
            return []
        body = json.dumps({"context": context, "k": 1, "exclude": exclude}).encode()
        req = urllib.request.Request(self.server + "/next", body, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.load(r)["tracks"]
        except urllib.error.HTTPError as e:
            log.warning("recommendation server said %s: %s", e.code, e.read().decode()[:200])
            if e.code == 503:                            # no embeddings yet: do not nag the server every few seconds
                self.retry_after = time.time() + 120
        except (urllib.error.URLError, OSError, ValueError) as e:
            log.warning("recommendation server not reachable (%s)", e)
        return []

    def add_one(self, context, exclude):
        for _ in range(3):                               # a suggestion MPD does not know is excluded and replaced
            tracks = self.ask(context, exclude)
            if not tracks:
                return None
            rel = tracks[0]["rel_path"]
            uri = self.to_uri(rel)
            if uri is None:
                log.warning("the player has no song matching '%s'", rel)
                exclude.append(rel)
                continue
            try:
                added = self.c.addid(uri)
                songid = added["id"] if isinstance(added, dict) else added   # python-mpd2 returns the id itself
            except CommandError as e:
                log.error("MPD refused '%s': %s (is MPD_PREFIX right?)", uri, e)
                exclude.append(rel)
                continue
            self.added_ids.append(songid)
            log.info("queued: %s - %s", tracks[0]["title"], tracks[0]["artist"])
            return rel
        return None


def add_args(ap, mpd_host_default="localhost"):
    e = os.environ.get
    ap.add_argument("--mpd-host", default=e("MPD_HOST", mpd_host_default))
    ap.add_argument("--mpd-port", type=int, default=int(e("MPD_PORT", "6600")))
    ap.add_argument("--mpd-password", default=e("MPD_PASSWORD", ""))
    ap.add_argument("--mpd-prefix", default=e("MPD_PREFIX", ""))
    ap.add_argument("--server", default=e("MUSICREC_SERVER", f"http://127.0.0.1:{e('MUSICREC_PORT', '8780')}"))
    ap.add_argument("--ahead", type=int, default=int(e("MUSICREC_QUEUE_AHEAD", "2")))
    ap.add_argument("--poll", type=float, default=float(e("MUSICREC_POLL_SECONDS", "2")))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_args(ap)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    Helper(args).run()


if __name__ == "__main__":
    main()
