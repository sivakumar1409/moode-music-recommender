#!/usr/bin/env python3
"""Recommendation server: always on, answers "what should play next?" in milliseconds.

It keeps the embeddings in memory (no AI model is loaded here, so it is light) and reloads them by itself
whenever the scheduled embedder has written new ones.

  GET  /health                     -> {"ok": true, "songs": 9134, "model": "clap", ...}
  POST /next   {"context": [rel_path, ...], "k": 1, "exclude": [rel_path, ...]}
        context = songs in play order, oldest first; the LAST one is "what plays before the suggestion".
        -> {"tracks": [{"rel_path", "title", "artist", "album", "score"}]}
  POST /reload                     -> force a reload

This file is the API part on its own (for tests and experiments). Day to day, musicrec_app.py runs it together
with the moOde helper and the control page as ONE program. Listens on 127.0.0.1 by default. Settings (environment):
MUSICREC_HOST, MUSICREC_PORT (8780), MUSICREC_MODEL (clap).
"""
import argparse
import json
import logging
import os
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

import config
import logsetup
import drives
import eventlog
import store
import playlists
import taste
from recommender import Recommender

log = logging.getLogger("musicrec.server")
RELOAD_CHECK_SECONDS = 30      # how often the embedding files are checked for new songs
TASTE_CHECK_SECONDS = 5        # how often the play log is checked (a skip is learned within seconds)
TASTE_REFRESH_SECONDS = 300    # time-of-day taste moves with the clock
MAX_CONTEXT = 40


def nfc(s):
    """Folder names made on a Mac and on Linux can differ only in how accents are encoded; compare normalised."""
    return unicodedata.normalize("NFC", s)


class State:
    def __init__(self, model):
        self.model = model
        self.lock = threading.Lock()
        self.sig = None
        self.rec = None
        self.index = {}          # NFC(rel_path) of every file copy -> row in the recommender
        self.loaded_at = 0.0
        self.taste = taste.Taste()
        self.taste_lock = threading.Lock()      # one re-learning at a time, so an older result can never overwrite a newer one
        self.taste_sig, self.taste_at = 0, 0.0
        self.offline = None         # ids of drives that are away right now
        self.playlist_src = None    # playlists.Source (set by musicrec_app when MPD is configured)

    @property
    def events(self):
        return eventlog.get()          # looked up when used, so a test can point the data folder somewhere else

    def signature(self):
        return tuple(p.stat().st_mtime_ns if p.exists() else 0 for p in (config.DB_PATH, config.EMB_DB_PATH))

    def reload(self, force=False):
        sig = self.signature()
        if not force and sig == self.sig:
            return False
        lib, emb = store.open_lib(), store.open_emb()
        try:
            groups = store.load_groups(self.model, lib, emb)
            row_of_gid = {int(g): i for i, g in enumerate(groups.gid)}
            index = {nfc(p): row_of_gid[g] for p, g in lib.execute("SELECT rel_path, group_id FROM tracks")
                     if g in row_of_gid}
        except SystemExit as e:                               # load_groups: no embeddings yet
            raise RuntimeError(str(e))
        finally:
            lib.close()
            emb.close()
        rec = Recommender(groups)
        pl = self.playlist_sets()
        try:
            with self.taste_lock:
                rec.bias = self.taste.compute(groups.X, groups.artist, groups.title, index, playlists=pl)
        except Exception as e:                                # learning must never stop recommendations
            log.warning("learning skipped: %s", e)
        with self.lock:
            self.rec, self.index, self.sig, self.loaded_at = rec, index, sig, time.time()
        log.info("loaded %d songs (%s)", len(groups.gid), self.model)
        return True

    def refresh_taste(self):
        """Re-learn from the play log now (the moOde helper calls this the moment you skip or finish a song)."""
        with self.lock:
            rec, index = self.rec, self.index
        if rec is None:
            return
        pl = self.playlist_sets()                  # read from MPD before taking the lock
        with self.taste_lock:
            sig = self.taste.mtime()
            bias = self.taste.compute(rec.g.X, rec.g.artist, rec.g.title, index, playlists=pl)
            with self.lock:
                if self.rec is rec:
                    rec.bias = bias
            self.taste_sig, self.taste_at = sig, time.time()

    def learning_info(self):
        return dict(self.taste.info)

    # ---- saved playlists as taste -------------------------------------------------------------------------
    def playlist_sets(self):
        """{name: [rel_path]} of the playlists that count as your taste right now (none when MPD is not set up)."""
        if self.playlist_src is None:
            return {}
        data = self.playlist_src.get()
        choices = playlists.load_choices()
        return {n: d["rel"] for n, d in data.items() if playlists.is_on(n, choices)}

    def playlist_list(self):
        """For the Recommender page: every playlist with how many of its songs are in the library, and whether it counts.
        None when playlists are not available here; never talks to MPD (the last reading is used)."""
        if self.playlist_src is None:
            return None
        data = self.playlist_src.peek()
        if data is None:
            return {"items": [], "loading": True}
        with self.lock:
            index = self.index
        choices = playlists.load_choices()
        items = [{"name": n, "songs": len({index[nfc(r)] for r in d["rel"] if nfc(r) in index}), "entries": d["entries"],
                  "streams": d["streams"], "on": playlists.is_on(n, choices)} for n, d in sorted(data.items(), key=lambda kv: kv[0].lower())]
        return {"items": items, "loading": False}

    def set_playlist(self, name, on):
        """Switch one playlist on or off as taste, and re-learn right away. -> (ok, message)"""
        if self.playlist_src is None:
            return False, "Playlists are not available here (the player is not set up)."
        data = self.playlist_src.get()
        if name not in data:
            return False, "No playlist called that."
        playlists.save_choice(name, on)
        self.refresh_taste()
        return True, f"'{name}' now counts as your taste." if on else f"'{name}' no longer counts as your taste."

    def nearest_of(self, rel, candidates, k=None):
        """Which of the candidate songs are among the k songs that sound closest to `rel`."""
        k = k or int(taste.settings()["neighbour_count"])
        with self.lock:
            rec, index = self.rec, self.index
            i = index.get(nfc(rel)) if rec is not None else None
            if i is None:
                return []
            sim = rec.g.X @ rec.g.X[i]
            sim[i] = -1.0
            near = set(np.argpartition(-sim, min(k, len(sim) - 1))[:k].tolist())
            return [c for c in candidates if index.get(nfc(c)) in near]

    def check_drives(self):
        """A drive unplugged (or plugged back in) is noticed within about 30 s, without waiting for the next scan:
        the index records it, and the next reload leaves that drive's songs out (or takes them back)."""
        conn = store.open_lib()
        try:
            off = drives.refresh_status(conn, config.DEFAULT_LIBRARY if config.DEFAULT_LIBRARY and config.DEFAULT_LIBRARY.is_dir() else None)
        finally:
            conn.close()
        if off != self.offline:
            if self.offline is not None:
                log.info("drives away: %s", ", ".join(sorted(o or "main library" for o in off)) or "none")
            self.offline = off

    def watch(self):
        tick = 0
        while True:
            time.sleep(TASTE_CHECK_SECONDS)
            tick += TASTE_CHECK_SECONDS
            try:
                if tick >= RELOAD_CHECK_SECONDS:
                    tick = 0
                    self.check_drives()
                    self.reload()
                if self.taste.mtime() != self.taste_sig or time.time() - self.taste_at > TASTE_REFRESH_SECONDS:
                    self.refresh_taste()
            except Exception as e:                            # database busy or half-written: try again later
                log.warning("reload skipped: %s", e)

    def algo_snapshot(self, rec):
        """The settings a recommendation was made with (stored once, referred to by a short id)."""
        return {"version": 1, "model": self.model, "songs": len(rec.g), "w_cur": rec.w_cur, "w_sess": rec.w_sess,
                "artist_window": rec.artist_window, "artist_penalty": rec.artist_penalty,
                "exclude_recent": rec.exclude_recent, "explore": rec.explore, "max_context": MAX_CONTEXT,
                "taste": taste.settings()}


    def suggest(self, context, k, exclude, source="api"):
        explain = []
        with self.lock:
            rec, index = self.rec, self.index
            if rec is None:
                return 503, {"error": "no_embeddings", "message": "no embeddings loaded yet"}
            rows = [index[nfc(p)] for p in context[-MAX_CONTEXT:] if nfc(p) in index]
            if not rows:
                return 404, {"error": "unknown_context", "message": "none of the context songs are in the library index"}
            skip = [index[nfc(p)] for p in exclude if nfc(p) in index]
            results = rec.next(rows[-1], rows[:-1], k=k, exclude=skip, explain=explain)
            g = rec.g
            tracks = [{"rel_path": g.best_path[i], "title": g.title[i], "artist": g.artist[i],
                       "album": g.album[i], "score": round(s, 4)} for i, s in results]
            now = g.title[rows[-1]]
            cands = [{"rel": g.best_path[c["row"]], **{key: round(v, 4) for key, v in c.items() if key != "row"}}
                     for c in explain]
            snapshot = self.algo_snapshot(rec)
        log.debug("candidates: %s", "; ".join(f"{c['rel'][-40:]} {c['score']:.3f} (cur {c['cur']:.3f} sess {c['sess']:.3f} "
                  f"artist {c['artist']:.2f} bias {c['bias']:+.3f})" for c in cands[:5]))
        log.info("next after '%s' -> %s", now, ", ".join(f"'{t['title']}'" for t in tracks))
        pick_id = self.events.pick(source, self.events.algo(snapshot), k, list(context[-MAX_CONTEXT:]),
                                   list(exclude), [t["rel_path"] for t in tracks], cands)
        return 200, {"tracks": tracks, "pick_id": pick_id}


def _starter(self, exclude=(), top=40):
    """A first song for when Play is pressed with nothing queued: one at random from the songs you are most likely
    to enjoy right now (the learned offsets: favourites, your overall taste, the time of day). Before anything is
    learned, any song in the library. Songs in `exclude` (what was played just before) are left out."""
    with self.lock:
        rec, index = self.rec, self.index
        if rec is None:
            return 503, {"error": "no_embeddings", "message": "The queue is empty, and the library has not been analysed yet."}
        n = len(rec.g)
        keep = np.ones(n, dtype=bool)
        for p in exclude:
            i = index.get(nfc(p))
            if i is not None:
                keep[i] = False
        rows = np.flatnonzero(keep)
        if not len(rows):
            rows = np.arange(n)
        if not len(rows):
            return 404, {"error": "empty", "message": "The queue is empty, and the library has no songs."}
        bias = np.asarray(rec.bias, dtype=float)[rows]
        liked = bias > 0
        if liked.any():
            best = rows[np.argsort(-bias)[:top]]
            best = best[np.asarray(rec.bias)[best] > 0]
            row, how = int(rec.rng.choice(best)), "taste"
        else:
            row, how = int(rec.rng.choice(rows)), "random"
        g = rec.g
        track = {"rel_path": g.best_path[row], "title": g.title[row], "artist": g.artist[row], "album": g.album[row],
                 "score": round(float(rec.bias[row]), 4)}
    log.info("nothing queued: starting with '%s' (%s)", track["title"], how)
    return 200, {"tracks": [track], "how": how}


State.starter = _starter


def api_health(state):
    with state.lock:
        n = len(state.rec.g) if state.rec is not None else 0
        loaded = state.loaded_at
    return {"ok": n > 0, "songs": n, "model": state.model, "loaded_at": loaded}


def api_next(state, body):
    """POST /next. Returns (http status, json body)."""
    ctx = body.get("context") or []
    if not isinstance(ctx, list) or not all(isinstance(x, str) for x in ctx):
        return 400, {"error": "context must be a list of paths"}
    try:
        k = max(1, min(int(body.get("k", 1)), 20))
    except (TypeError, ValueError):
        return 400, {"error": "k must be a number"}
    return state.suggest(ctx, k, body.get("exclude") or [])


def api_reload(state):
    try:
        return 200, {"reloaded": state.reload(force=True)}
    except Exception as e:
        return 500, {"error": str(e)}


def read_json(handler):
    try:
        length = int(handler.headers.get("Content-Length") or 0)
        return json.loads(handler.rfile.read(length) or b"{}")
    except (ValueError, json.JSONDecodeError):
        return None


def make_handler(state):
    """The API as a small server of its own (the all-in-one program, musicrec_app.py, serves the same routes)."""
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == "/health":
                self._send(200, api_health(state))
            else:
                self._send(404, {"error": "not_found"})

        def do_POST(self):
            body = read_json(self)
            if body is None:
                return self._send(400, {"error": "bad_json"})
            if self.path == "/next":
                self._send(*api_next(state, body))
            elif self.path == "/reload":
                self._send(*api_reload(state))
            else:
                self._send(404, {"error": "not_found"})

        def log_message(self, *a):                            # request lines are logged by suggest() instead
            pass

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=os.environ.get("MUSICREC_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("MUSICREC_PORT", "8780")))
    ap.add_argument("--model", default=os.environ.get("MUSICREC_MODEL", "clap"))
    args = ap.parse_args()
    logsetup.setup("server")

    state = State(args.model)
    try:
        state.reload(force=True)
    except Exception as e:                                    # still start: the embedder may fill the database later
        log.warning("starting without embeddings: %s", e)
    threading.Thread(target=state.watch, daemon=True).start()
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    log.info("listening on http://%s:%d", args.host, args.port)
    srv.serve_forever()


if __name__ == "__main__":
    main()
