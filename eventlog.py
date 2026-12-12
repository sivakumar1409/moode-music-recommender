#!/usr/bin/env python3
"""Everything that happens, kept for later: data/events.sqlite.

The learning rules (taste.py) and the recommender will change over time. To try a new idea on what you really
listened to, instead of waiting weeks for new data, we keep the raw record, not only today's conclusions.
Nothing here is ever deleted or summarised by the program. Three tables:

  events   one row per thing that happened at the player or in the queue, with the time, the listening session,
           the song, its place in the queue and the details as JSON. Types:
             helper_start, mpd_connect, mpd_lost                     the logger itself (shows gaps in the record)
             session_start                                           first activity after 30+ minutes of quiet
             play_start     song, queue position, queue length, who queued it (recommender / you), which pick
                            chose it, how it began (auto / skip / jump), audio format, bitrate, volume, modes
             play_end       seconds played, duration, outcome (finished / skipped / stopped), why it ended
                            (finished / skipped_next / skipped_jump / stopped), pauses, seconds paused, seeks
             pause, resume, stop, play, seek (from, to), volume, mode_change (random / repeat / single / consume)
             queue_add            a song the recommender queued (with its pick)
             queue_add_user       a song you queued yourself (or a whole album: queue_add_user_bulk)
             queue_remove_user    a song removed from the queue by you BEFORE it played ("ours": we had queued it)
             queue_swap_out       a queued song we took out because it sounded like one you just skipped
             queue_clear, queue_reorder, add_refused
  picks    every recommendation: the songs it was based on, the 20 best candidates with their score split into
           its parts (sound match to the current song, to the session, same-artist penalty, learned offset,
           random exploration), which one was chosen, and which settings were in force (algo_id)
  algo     the settings behind each algo_id (weights, learning numbers, model, library size), stored once

  python export_data.py --out ~/music-data       writes CSV/JSON files for analysis
"""
import hashlib
import json
import logging
import sqlite3
import threading
import time

import config

log = logging.getLogger("musicrec.events")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, ts REAL, session INTEGER, type TEXT, songid TEXT, rel_path TEXT,
  pos INTEGER, elapsed REAL, duration REAL, data TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS events_type ON events(type, ts);
CREATE TABLE IF NOT EXISTS picks(
  id INTEGER PRIMARY KEY, ts REAL, source TEXT, algo_id TEXT, k INTEGER, context TEXT, exclude TEXT,
  chosen TEXT, candidates TEXT);
CREATE TABLE IF NOT EXISTS algo(id TEXT PRIMARY KEY, ts REAL, json TEXT);
"""


class EventLog:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.db = None
        self.known_algo = set()
        self.warned = False

    def _open(self):
        if self.db is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            try:
                self.db.execute("PRAGMA journal_mode=WAL")      # readers (the control page, exports) never block writes
            except sqlite3.Error:
                pass
            self.db.executescript(SCHEMA)
            self.db.commit()
        return self.db

    def _run(self, sql, args=()):
        """Run one write. Never raises: keeping the record must never get in the way of playing music."""
        try:
            with self.lock:
                db = self._open()
                cur = db.execute(sql, args)
                db.commit()
                return cur.lastrowid
        except (sqlite3.Error, OSError) as e:
            if not self.warned:
                self.warned = True
                log.warning("cannot write the event log (%s); music and recommendations are not affected", e)
            return None

    def log(self, type, session=None, songid=None, rel=None, pos=None, elapsed=None, duration=None, ts=None, **data):
        return self._run("INSERT INTO events(ts, session, type, songid, rel_path, pos, elapsed, duration, data) "
                         "VALUES(?,?,?,?,?,?,?,?,?)",
                         (ts or time.time(), session, type, None if songid is None else str(songid), rel, pos, elapsed,
                          duration, json.dumps(data, ensure_ascii=False) if data else None))

    def algo(self, snapshot):
        """Store the settings behind a recommendation once; returns their short id."""
        text = json.dumps(snapshot, sort_keys=True, ensure_ascii=False)
        aid = hashlib.sha1(text.encode()).hexdigest()[:10]
        if aid not in self.known_algo:
            self._run("INSERT OR IGNORE INTO algo(id, ts, json) VALUES(?,?,?)", (aid, time.time(), text))
            self.known_algo.add(aid)
        return aid

    def pick(self, source, algo_id, k, context, exclude, chosen, candidates):
        return self._run("INSERT INTO picks(ts, source, algo_id, k, context, exclude, chosen, candidates) "
                         "VALUES(?,?,?,?,?,?,?,?)",
                         (time.time(), source, algo_id, k, json.dumps(context, ensure_ascii=False),
                          json.dumps(exclude, ensure_ascii=False), json.dumps(chosen, ensure_ascii=False),
                          json.dumps(candidates, ensure_ascii=False)))

    def counts(self):
        try:
            with self.lock:
                db = self._open()
                out = {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("events", "picks")}
                first = db.execute("SELECT MIN(ts) FROM events").fetchone()[0]
            out["since"] = first
            out["bytes"] = self.path.stat().st_size if self.path.exists() else 0
            return out
        except (sqlite3.Error, OSError):
            return {"events": 0, "picks": 0, "since": None, "bytes": 0}


_logs = {}


def get(path=None):
    """The one shared log (the server and the helper write to the same object)."""
    path = path or (config.DATA / "events.sqlite")
    if path not in _logs:
        _logs[path] = EventLog(path)
    return _logs[path]
