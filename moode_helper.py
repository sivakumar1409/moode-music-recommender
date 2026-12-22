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
import logsetup
import drives
import eventlog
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


class DriveNames:
    """moOde's names for the extra drives: a USB drive 'MYUSB' is USB/MYUSB/..., a NAS share is NAS/<name>/...
    Song names in our index are '@MYUSB/...'. The list of drives comes from the library index and is re-read often."""
    REFRESH = 60

    def __init__(self):
        self.kinds, self.loaded = {}, 0.0

    def _load(self):
        if time.time() - self.loaded < self.REFRESH:
            return
        self.loaded = time.time()
        try:
            db = sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True, timeout=5)
            self.kinds = {rid: kind for rid, kind in db.execute("SELECT id, kind FROM roots WHERE id != ''")}
            db.close()
        except sqlite3.Error:
            pass

    def to_rel(self, uri):
        self._load()
        parts = (uri or "").split("/", 2)
        want = {"USB": "usb", "NAS": "nas"}.get(parts[0])
        if len(parts) == 3 and want and self.kinds.get(parts[1]) == want:
            return f"@{parts[1]}/{parts[2]}"
        return None

    def to_uri(self, rel):
        self._load()
        rid, inner = drives.split_rel(rel)
        prefix = drives.player_prefix(rid, self.kinds) if rid else None
        return f"{prefix}/{inner}" if prefix else None


class PathMap:
    """Library song names <-> moOde/MPD paths. One place for the three layouts: a plain prefix (MPD_PREFIX), matching
    by album folder and file name (MPD_PREFIX=@leaf), and the extra drives (USB/<name>, NAS/<name>)."""

    def __init__(self, prefix):
        self.prefix = (prefix or "").strip("/")
        self.leaf = LeafMap() if self.prefix == "@leaf" else None
        self.drive_names = DriveNames()

    def to_rel(self, uri):
        if self.leaf:
            return self.leaf.to_rel(uri)
        return self.drive_names.to_rel(uri) or uri_to_rel(uri, self.prefix)

    def to_uri(self, rel, client):
        if self.leaf:
            return self.leaf.to_uri(rel, client)
        if drives.root_of(rel):
            return self.drive_names.to_uri(rel)
        return rel_to_uri(rel, self.prefix)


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
    """data/plays.sqlite: one row per song played (the learning rules read it). The richer record of everything
    else is in data/events.sqlite (eventlog.py)."""
    EXTRA = (("pick_id", "INTEGER"), ("queue_pos", "INTEGER"), ("via", "TEXT"), ("end_reason", "TEXT"),
             ("pauses", "INTEGER"), ("pause_seconds", "REAL"), ("seeks", "INTEGER"), ("session", "INTEGER"))

    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.execute("""CREATE TABLE IF NOT EXISTS plays(
            id INTEGER PRIMARY KEY, started REAL, rel_path TEXT, added_by TEXT, prev_rel_path TEXT,
            duration REAL, played REAL, outcome TEXT, hour INTEGER, weekday INTEGER)""")
        have = {r[1] for r in self.db.execute("PRAGMA table_info(plays)")}
        for name, kind in self.EXTRA:                      # older logs gain the new columns, keeping their rows
            if name not in have:
                self.db.execute(f"ALTER TABLE plays ADD COLUMN {name} {kind}")
        self.db.commit()

    def start(self, rel, added_by, prev, pick_id=None, queue_pos=None, via=None, session=None):
        lt = time.localtime()
        cur = self.db.execute("INSERT INTO plays(started, rel_path, added_by, prev_rel_path, hour, weekday, pick_id, "
                              "queue_pos, via, session) VALUES(?,?,?,?,?,?,?,?,?,?)",
                              (time.time(), rel, added_by, prev, lt.tm_hour, lt.tm_wday, pick_id, queue_pos, via, session))
        self.db.commit()
        return cur.lastrowid

    def finish(self, row, played, duration, outcome, end_reason=None, pauses=0, pause_seconds=0.0, seeks=0):
        self.db.execute("UPDATE plays SET played=?, duration=?, outcome=?, end_reason=?, pauses=?, pause_seconds=?, "
                        "seeks=? WHERE id=?", (played, duration, outcome, end_reason, pauses, pause_seconds, seeks, row))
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
        self.last_pick = None
        self.last_end = None
        self.status_text = "starting"
        self.host, self.port, self.password = a.mpd_host, a.mpd_port, a.mpd_password
        self.prefix = (a.mpd_prefix or "").strip("/")
        self.pathmap = PathMap(self.prefix)
        self.server = (getattr(a, "server", "") or "").rstrip("/")
        self.ahead, self.poll = a.ahead, a.poll
        self.playlog = PlayLog(config.DATA / "plays.sqlite")
        self.session, self.last_activity = None, 0.0
        self.prev = None                                 # the previous status poll, to spot pauses, seeks, changes
        self.queue_ids = None                            # queue as last seen: song id -> (rel, position)
        self.started_ids = collections.deque(maxlen=500) # songs that have started playing (consume mode removes them)
        self.removed_by_us = collections.deque(maxlen=50)
        self.pick_of = collections.OrderedDict()         # song id -> the pick that chose it
        self.c = None
        self.cur = None                                  # the song being tracked for the play log
        self.history = collections.deque(maxlen=HISTORY) # library songs played recently, oldest first
        self.added_ids = collections.deque(maxlen=200)   # MPD song ids that WE queued
        self.retry_after = 0.0
        self.warned = set()
        self.score_of = collections.OrderedDict()       # song id -> the recommender's score when WE queued it
        self.hold = False                                # room correction clips are playing (room.py): look away
        self.auto = self._load_auto()                    # keep the queue topped up with recommendations (page switch)

    @staticmethod
    def _auto_file():
        return config.DATA / "autoqueue.json"

    def _load_auto(self):
        try:
            return bool(json.loads(self._auto_file().read_text()).get("on", True))
        except (OSError, ValueError, AttributeError):
            return True

    def set_auto(self, on):
        self.auto = bool(on)
        try:
            self._auto_file().write_text(json.dumps({"on": self.auto}))
        except OSError as e:
            log.warning("could not save the auto-recommend switch: %s", e)
        self.ev("auto_queue", on=self.auto)
        log.info("auto-recommend %s", "on" if self.auto else "off")

    def feedback(self, kind, rel):
        """'more' / 'less' like this from the page. The song being played gets the verdict when it ends; any other
        song gets a play-log row of its own, so the learning sees it either way."""
        c = self.cur
        if c and c["rel"] == rel:
            c["verdict"] = kind
        else:
            row = self.playlog.start(rel, "other", None)
            self.playlog.finish(row, 0.0, 0.0, "skipped" if kind == "less" else "finished",
                                "disliked" if kind == "less" else "liked")
            if kind == "less":
                self.skipped.append(rel)
            if self.on_play:
                try:
                    self.on_play()
                except Exception as e:
                    log.warning("learning update failed: %s", e)
        self.ev("feedback", rel=rel, kind=kind)

    @property
    def events(self):
        return eventlog.get()

    def to_rel(self, uri):
        return self.pathmap.to_rel(uri)

    def to_uri(self, rel):
        return self.pathmap.to_uri(rel, self.c)

    # ---- the event log ----------------------------------------------------------------------------------
    def ev(self, type, now=None, **kw):
        """Write one event (never raises). A new listening session starts after 30 minutes without activity."""
        now = now or time.time()
        log.debug("event %s %s", type, {k: v for k, v in kw.items() if v is not None})
        if type in ("play_start", "play_end", "pause", "resume", "play", "stop", "seek", "queue_add_user",
                    "queue_remove_user", "volume", "mode_change") and (self.session is None or now - self.last_activity > 1800):
            self.session = int(now)
            self.events.log("session_start", session=self.session, ts=now)
        if type in ("play_start", "play_end", "pause", "resume", "play", "seek", "queue_add_user", "queue_remove_user"):
            self.last_activity = now
        return self.events.log(type, session=self.session, ts=now, **kw)

    def observe(self, st):
        """Compare this status with the previous one and record what changed: pause/resume/stop, seeks, volume,
        play modes, and the queue (songs added or removed by you)."""
        now, prev = time.time(), self.prev
        state, songid = st.get("state"), st.get("songid")
        elapsed, duration = elapsed_duration(st)
        pos = int(st["song"]) if "song" in st else None
        if prev:
            if state != prev["state"]:
                kind = {"pause": "pause", "stop": "stop"}.get(state) or ("resume" if prev["state"] == "pause" else "play")
                self.ev(kind, now=now, songid=songid, pos=pos, elapsed=elapsed)
                cur = self.cur if self.cur and self.cur["songid"] == songid else None
                if cur and state == "pause":
                    cur["pauses"] += 1
                    cur["pause_since"] = now
                elif cur and prev["state"] == "pause" and cur.get("pause_since"):
                    cur["pause_seconds"] += now - cur.pop("pause_since")
            elif state == "play" and songid is not None and songid == prev["songid"]:
                expected = prev["elapsed"] + (now - prev["time"])
                if abs(elapsed - expected) > max(4.0, 2 * self.poll + 2):
                    self.ev("seek", now=now, songid=songid, pos=pos, elapsed=elapsed, duration=duration,
                            frm=round(prev["elapsed"], 1), to=round(elapsed, 1))
                    if self.cur and self.cur["songid"] == songid:
                        self.cur["seeks"] += 1
            for key in ("random", "repeat", "single", "consume"):
                if st.get(key) != prev["st"].get(key):
                    self.ev("mode_change", now=now, mode=key, old=prev["st"].get(key), new=st.get(key))
            if st.get("volume") != prev["st"].get("volume"):
                self.ev("volume", now=now, old=prev["st"].get("volume"), new=st.get("volume"))
            if (st.get("playlist"), st.get("playlistlength")) != (prev["st"].get("playlist"), prev["st"].get("playlistlength")):
                self.diff_queue(now)
        else:
            self.ev("mpd_connect", now=now, state=state, queue=int(st.get("playlistlength", 0)))
            self.diff_queue(now, baseline=True)
        self.prev = {"state": state, "songid": songid, "elapsed": elapsed, "time": now, "st": dict(st)}

    def diff_queue(self, now, baseline=False):
        """The queue changed: who added or removed what? Songs we queued and took out ourselves are not 'you'."""
        try:
            if int(self.prev["st"].get("playlistlength", 0) if self.prev and not baseline else 0) > 2000:
                return
            entries = self.c.playlistinfo()
        except (CommandError, MPDError, KeyError, ValueError):
            return
        new = {str(e["id"]): (self.to_rel(e.get("file")) or e.get("file"), i) for i, e in enumerate(entries) if "id" in e}
        old, self.queue_ids = self.queue_ids, new
        if old is None or baseline:
            return
        ours = {str(i) for i in self.added_ids}
        added = [i for i in new if i not in old and i not in ours]
        gone = [i for i in old if i not in new]
        if not new and old:
            return self.ev("queue_clear", now=now, count=len(old), ours=len([i for i in old if i in ours]))
        if len(added) > 5:
            self.ev("queue_add_user_bulk", now=now, count=len(added), first=[new[i][0] for i in added[:10]])
        else:
            for i in added:
                self.ev("queue_add_user", now=now, songid=i, rel=new[i][0], pos=new[i][1])
        for i in gone:
            if i in set(map(str, self.started_ids)) or i in set(map(str, self.removed_by_us)):
                continue                                   # played already (consume mode), or we took it out
            self.ev("queue_remove_user", now=now, songid=i, rel=old[i][0], pos=old[i][1], ours=i in ours)
        common = [i for i in old if i in new]
        if [i for i in new if i in old] != common:
            self.ev("queue_reorder", now=now, count=len(common))

    # ---- connection -------------------------------------------------------------------------------------
    def connect(self):
        c = MPDClient()
        c.timeout = 10
        c.connect(self.host, self.port)
        if self.password:
            c.password(self.password)
        self.c = c
        self.prev, self.queue_ids = None, None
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
        self.ev("helper_start", prefix=self.prefix, ahead=self.ahead)
        backoff = 2
        while True:
            try:
                self.connect()
                backoff = 2
                while True:
                    self.tick()
                    time.sleep(self.poll)
            except (MPDError, OSError) as e:
                self.ev("mpd_lost", error=str(e))
                self.status_text = f"waiting for MPD ({e})"
                log.warning("lost contact with MPD (%s); retrying in %ds", e, backoff)
                self.disconnect()
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
            except Exception:                            # a bug must not silently end the helper: log it and start over
                log.exception("unexpected error; reconnecting in %ds", backoff)
                self.status_text = "restarting after an error"
                self.disconnect()
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)

    def tick(self):
        st = self.c.status()
        if self.hold:                                    # test clips are not listening: nothing is learned or queued
            if self.cur:
                self.track_playback(st, False)           # the interrupted song counts as stopped, never as skipped
            self.prev, self.queue_ids = None, None       # start afresh afterwards
            return
        try:
            self.observe(st)
        except (MPDError, OSError):
            raise
        except Exception:                                # the record must never stop the queue logic
            log.exception("could not record an event (continuing)")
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
            if c.get("pause_since"):
                c["pause_seconds"] += time.time() - c.pop("pause_since")
            new_pos = int(st["song"]) if playing and "song" in st else None
            reason = ("finished" if outcome == "finished" else "stopped" if outcome == "stopped" else
                      "skipped_next" if new_pos == c["pos"] + 1 else "skipped_jump")
            verdict = c.get("verdict")                   # "more" / "less like this" from the page wins
            if verdict == "less":
                outcome, reason = ("skipped" if outcome != "finished" else outcome), "disliked"
            elif verdict == "more":
                reason = "liked"
            c["end_reason"] = reason
            self.playlog.finish(c["row"], c["elapsed"], c["duration"], outcome, reason, c["pauses"],
                                round(c["pause_seconds"], 1), c["seeks"])
            self.ev("play_end", songid=c["songid"], rel=c["rel"], pos=c["pos"], elapsed=c["elapsed"],
                    duration=c["duration"], outcome=outcome, end_reason=reason, pauses=c["pauses"],
                    pause_seconds=round(c["pause_seconds"], 1), seeks=c["seeks"], added_by=c["by"],
                    pick_id=c["pick_id"], next_pos=new_pos,
                    early_skip=bool(outcome == "skipped" and taste.is_early_skip(c["elapsed"], c["duration"])))
            if verdict == "less" or (verdict != "more" and outcome == "skipped" and taste.is_early_skip(c["elapsed"], c["duration"])):
                self.skipped.append(c["rel"])              # a song you rejected must not steer what comes next
                self.just_skipped = c["rel"]
            else:
                self.history.append(c["rel"])
            if (outcome in ("finished", "skipped") or verdict) and self.on_play:
                try:
                    self.on_play()
                except Exception as e:
                    log.warning("learning update failed: %s", e)
            self.last_end = reason
            self.cur = None
        if playing:
            song = self.c.currentsong()
            rel = self.to_rel(song.get("file"))
            if rel is None:                              # radio or a file outside the library
                self.cur = None
                return
            by = "recommender" if st["songid"] in self.added_ids else "other"
            prev = self.history[-1] if self.history else None
            pos = int(st["song"]) if "song" in st else None
            pick_id = self.pick_of.get(str(st["songid"]))
            via = "auto" if (self.last_end == "finished" or self.last_end is None) else "user"
            self.started_ids.append(st["songid"])
            self.ev("play_start", songid=st["songid"], rel=rel, pos=pos, elapsed=elapsed, duration=duration,
                    added_by=by, pick_id=pick_id, queue_len=int(st.get("playlistlength", 0)), prev=prev, via=via,
                    audio=st.get("audio"), bitrate=st.get("bitrate"), volume=st.get("volume"),
                    modes={k: st.get(k) for k in ("random", "repeat", "single", "consume")})
            row = self.playlog.start(rel, by, prev, pick_id, pos, via, self.session)
            self.cur = {"songid": st["songid"], "rel": rel, "row": row, "elapsed": elapsed, "duration": duration,
                        "pos": pos if pos is not None else -1, "by": by, "pick_id": pick_id, "pauses": 0,
                        "pause_seconds": 0.0, "seeks": 0}

    # ---- keep the queue topped up -----------------------------------------------------------------------
    def ensure_ahead(self, st):
        if not self.auto:
            return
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
                self.removed_by_us.append(ours[rel])
                self.ev("queue_swap_out", songid=ours[rel], rel=rel, because=skipped)
                self.c.deleteid(ours[rel])
                log.info("took out a queued song too like the one you skipped: %s", rel.rsplit("/", 1)[-1])
            except (CommandError, MPDError) as e:
                log.warning("could not remove a queued song: %s", e)

    def ask(self, context, exclude):
        if self.suggest is not None:
            code, out = self.suggest(context, 1, exclude, source="helper")
            if code == 200:
                self.last_pick = out.get("pick_id")
                return out["tracks"]
            log.warning("recommender said %s: %s", code, out.get("message") or out.get("error"))
            if code == 503:                              # no embeddings yet: do not nag every few seconds
                self.retry_after = time.time() + 120
            return []
        body = json.dumps({"context": context, "k": 1, "exclude": exclude}).encode()
        req = urllib.request.Request(self.server + "/next", body, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                out = json.load(r)
                self.last_pick = out.get("pick_id")
                return out["tracks"]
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
                self.ev("add_refused", rel=rel, error=str(e), pick_id=self.last_pick)
                exclude.append(rel)
                continue
            self.added_ids.append(songid)
            self.pick_of[str(songid)] = self.last_pick
            self.score_of[str(songid)] = tracks[0].get("score")
            while len(self.score_of) > 300:
                self.score_of.popitem(last=False)
            while len(self.pick_of) > 300:
                self.pick_of.popitem(last=False)
            self.ev("queue_add", songid=songid, rel=rel, pick_id=self.last_pick, title=tracks[0]["title"],
                    artist=tracks[0]["artist"], score=tracks[0]["score"])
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
    logsetup.setup("helper")
    Helper(args).run()


if __name__ == "__main__":
    main()
