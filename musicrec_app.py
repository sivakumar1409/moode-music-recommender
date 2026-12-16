#!/usr/bin/env python3
"""The always-on program: recommender + moOde helper + control page, in ONE process (one port, one service).

  * the recommender keeps the embeddings in memory and picks the next song (no AI model is loaded, so it is light)
  * the moOde helper (a thread) watches the player and keeps the next songs queued; it asks the recommender
    directly, no network in between
  * it learns from your skips and plays (taste.py): skipped songs, their neighbours and artists are pushed down,
    what you finish is pushed up; see the "Learning" card on the page
  * the control page (http://<this machine>:8780) shows what is running and starts/stops the embedder by hand

The embedder is NOT part of it: update.py is a separate program, started every 2 hours by a timer or by the
button on the control page. Only one embedder runs at a time (a second start is ignored), and either way it can
be stopped from the page.

Routes: GET / (control page), GET /health, POST /next, POST /reload, and the page's own /api/... calls.

Settings (environment, normally in musicrec.env): MUSICREC_HOST (0.0.0.0), MUSICREC_PORT (8780), MUSICREC_MODEL
(clap), and for the helper MPD_HOST (empty = no helper), MPD_PORT, MPD_PASSWORD, MPD_PREFIX, MUSICREC_QUEUE_AHEAD.

There is no password on the page: anyone on your network can start or stop the embedder, and that is all they can
do. MUSICREC_HOST=127.0.0.1 keeps it to the machine itself.
"""
import argparse
import logging
import os
import threading
from http.server import ThreadingHTTPServer

import config
import logsetup
import moode_helper
import player as player_mod
import sysmon
import server
import playlists
import taste
import webui

log = logging.getLogger("musicrec")


def build(args):
    """Create the recommender state, the helper thread (if MPD_HOST is set) and the HTTP server. Returns
    (http server, state, helper or None); nothing is started except the helper and reload threads."""
    state = server.State(args.model)
    if args.mpd_host:                                         # saved playlists count as taste (read-only)
        state.playlist_src = playlists.Source(args.mpd_host, args.mpd_port, args.mpd_password,
                                              moode_helper.PathMap(args.mpd_prefix))
    try:
        state.reload(force=True)
    except Exception as e:                                    # still start: the embedder may fill the database later
        log.warning("starting without embeddings: %s", e)
    threading.Thread(target=state.watch, daemon=True).start()

    helper = thread = None
    if args.mpd_host:
        helper = moode_helper.Helper(args, suggest=state.suggest, on_play=state.refresh_taste, nearest=state.nearest_of)
        thread = threading.Thread(target=helper.run, name="moode-helper", daemon=True)
        thread.start()
    else:
        log.info("MPD_HOST is not set: the moOde helper is off (recommender and control page only)")

    player = None
    if args.mpd_host:
        player = player_mod.Player(args.mpd_host, args.mpd_port, args.mpd_password,
                                   pathmap=moode_helper.PathMap(args.mpd_prefix), suggest=state.suggest, starter=state.starter,
                                   rec_ids=(lambda: helper.added_ids) if helper else None, helper=helper)
        player.start()

    def server_info():
        h = server.api_health(state)
        return {"running": True, "ok": h["ok"], "songs": h["songs"], "model": h["model"]}

    def helper_info():
        if helper is None:
            return {"running": False, "ok": False, "detail": "off (MPD_HOST is not set)"}
        alive = thread.is_alive()
        return {"running": alive, "ok": alive and helper.status_text == "connected",
                "detail": helper.status_text if alive else "stopped"}

    def reload_info():
        code, out = server.api_reload(state)
        if code == 200:
            return True, "Reloaded." if out["reloaded"] else "Already up to date."
        return False, f"Reload failed: {out.get('error')}"

    monitor = sysmon.Sampler(data_dir=str(config.DATA)).start()
    webui.HOOKS.update(server=server_info, helper=helper_info, reload=reload_info, learning=state.learning_info,
                       learning_toggle=lambda on: (taste.set_enabled(on), state.refresh_taste()), player=player,
                       playlists=state.playlist_list, playlist_toggle=state.set_playlist,
                       sysmon=monitor)

    class Handler(webui.Handler):
        def do_GET(self):
            if self.path == "/health":
                return self._send(200, server.api_health(state))
            super().do_GET()

        def do_POST(self):
            if self.path in ("/next", "/reload"):
                body = server.read_json(self)
                if body is None:
                    return self._send(400, {"error": "bad_json"})
                return self._send(*(server.api_next(state, body) if self.path == "/next" else server.api_reload(state)))
            super().do_POST()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    return srv, state, helper


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=os.environ.get("MUSICREC_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("MUSICREC_PORT", "8780")))
    ap.add_argument("--model", default=os.environ.get("MUSICREC_MODEL", "clap"))
    moode_helper.add_args(ap, mpd_host_default="")
    args = ap.parse_args()
    logsetup.setup("musicrec")
    srv, _, _ = build(args)
    log.info("control page and API on http://%s:%d", args.host, args.port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
