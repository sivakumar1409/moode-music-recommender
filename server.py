#!/usr/bin/env python3
"""Recommendation server: always on, answers "what should play next?" in milliseconds.

It keeps the embeddings in memory (no AI model is loaded here, so it is light) and reloads them by itself
whenever the scheduled embedder has written new ones.

  GET  /health                     -> {"ok": true, "songs": 9134, "model": "clap", ...}
  POST /next   {"context": [rel_path, ...], "k": 1, "exclude": [rel_path, ...]}
        context = songs in play order, oldest first; the LAST one is "what plays before the suggestion".
        -> {"tracks": [{"rel_path", "title", "artist", "album", "score"}]}
  POST /reload                     -> force a reload

Listens on 127.0.0.1 by default (the moOde helper runs on the same machine). Settings (environment):
MUSICREC_HOST, MUSICREC_PORT (8765), MUSICREC_MODEL (clap).
"""
import argparse
import json
import logging
import os
import threading
import time
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config
import store
from recommender import Recommender

log = logging.getLogger("musicrec.server")
RELOAD_CHECK_SECONDS = 30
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
        with self.lock:
            self.rec, self.index, self.sig, self.loaded_at = rec, index, sig, time.time()
        log.info("loaded %d songs (%s)", len(groups.gid), self.model)
        return True

    def watch(self):
        while True:
            time.sleep(RELOAD_CHECK_SECONDS)
            try:
                self.reload()
            except Exception as e:                            # database busy or half-written: try again later
                log.warning("reload skipped: %s", e)

    def suggest(self, context, k, exclude):
        with self.lock:
            rec, index = self.rec, self.index
            if rec is None:
                return 503, {"error": "no_embeddings", "message": "no embeddings loaded yet"}
            rows = [index[nfc(p)] for p in context[-MAX_CONTEXT:] if nfc(p) in index]
            if not rows:
                return 404, {"error": "unknown_context", "message": "none of the context songs are in the library index"}
            skip = [index[nfc(p)] for p in exclude if nfc(p) in index]
            results = rec.next(rows[-1], rows[:-1], k=k, exclude=skip)
            g = rec.g
            tracks = [{"rel_path": g.best_path[i], "title": g.title[i], "artist": g.artist[i],
                       "album": g.album[i], "score": round(s, 4)} for i, s in results]
            now = g.title[rows[-1]]
        log.info("next after '%s' -> %s", now, ", ".join(f"'{t['title']}'" for t in tracks))
        return 200, {"tracks": tracks}


def make_handler(state):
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
                with state.lock:
                    n = len(state.rec.g) if state.rec is not None else 0
                    loaded = state.loaded_at
                self._send(200, {"ok": n > 0, "songs": n, "model": state.model, "loaded_at": loaded})
            else:
                self._send(404, {"error": "not_found"})

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._send(400, {"error": "bad_json"})
            if self.path == "/next":
                ctx = body.get("context") or []
                if not isinstance(ctx, list) or not all(isinstance(x, str) for x in ctx):
                    return self._send(400, {"error": "context must be a list of paths"})
                k = max(1, min(int(body.get("k", 1)), 20))
                code, out = state.suggest(ctx, k, body.get("exclude") or [])
                self._send(code, out)
            elif self.path == "/reload":
                try:
                    self._send(200, {"reloaded": state.reload(force=True)})
                except Exception as e:
                    self._send(500, {"error": str(e)})
            else:
                self._send(404, {"error": "not_found"})

        def log_message(self, *a):                            # request lines are logged by suggest() instead
            pass

    return Handler


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=os.environ.get("MUSICREC_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("MUSICREC_PORT", "8765")))
    ap.add_argument("--model", default=os.environ.get("MUSICREC_MODEL", "clap"))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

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
