"""The player behind the web page: play, queue, browse, search, playlists and cover art, all through MPD (moOde's
player). The page (ui/app.html) is loaded once; after that it only calls this API, and changes are pushed to it
(server-sent events), so it never has to poll.

  GET  /api/player/state                         now playing + status
  GET  /api/player/queue                         the queue
  GET  /api/player/browse?path=...               folders, songs and playlists at a path
  GET  /api/player/search?q=...&by=any|artist|album|title
  GET  /api/player/library?kind=artists|albums|tracks&artist=&album=
  GET  /api/player/playlists[?name=...]          all playlists, or the songs of one
  GET  /api/player/art?uri=...                   cover art (cached)
  GET  /api/player/stream                        server-sent events: status, queue, playlists, library
  POST /api/player/cmd        {cmd, ...}         play pause toggle stop next prev seek volume repeat random single consume playid playpos
  POST /api/player/queue      {action, ...}      add addplay playnext replace remove clear move shuffle
  POST /api/player/playlist   {action, ...}      save load rename delete add remove
  POST /api/player/similar    {uri, play}        queue songs that sound like this one (the recommender)
  GET  /api/player/upnext                        what the recommender plays next, with a match score and a reason
  POST /api/player/feedback   {kind, uri}        "more" / "less" like this: the learning takes it as a strong signal
  GET  /api/player/auto,  POST {on}              the recommender keeping the queue topped up: on / off

Two MPD connections: one for commands (one at a time), one that only waits for changes (idle).
"""
import json
import logging
import os
import queue as pyqueue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

from mpd import CommandError, ConnectionError as MPDConnectionError, MPDClient

import covers
import renderers as renderers_mod

log = logging.getLogger("musicrec.player")

# the Listen Deeper mark on warm paper: the picture for songs without cover art (thumbnails ask with ph=1)
PLACEHOLDER = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="-60 -50 240 240"><rect x="-60" y="-50" width="240" height="240" fill="#F4F1EA"/>'
               b'<path d="M40 4 Q60 -5 80 4" fill="none" stroke="#B8864B" stroke-width="3" stroke-linecap="round"/>'
               b'<path d="M30 -6 Q60 -17 90 -6" fill="none" stroke="#B8864B" stroke-width="3" stroke-linecap="round" stroke-opacity="0.55"/>'
               b'<path d="M40 116 Q60 125 80 116" fill="none" stroke="#B8864B" stroke-width="3" stroke-linecap="round"/>'
               b'<path d="M30 126 Q60 137 90 126" fill="none" stroke="#B8864B" stroke-width="3" stroke-linecap="round" stroke-opacity="0.55"/>'
               b'<polygon points="26,18 94,18 64,58 56,58" fill="#121417"/><ellipse cx="60" cy="18" rx="34" ry="7" fill="#121417"/>'
               b'<ellipse cx="60" cy="18" rx="28" ry="4" fill="none" stroke="#F4F1EA" stroke-opacity="0.35" stroke-width="1"/>'
               b'<polygon points="56,62 64,62 94,102 26,102" fill="#B8864B"/><ellipse cx="60" cy="102" rx="34" ry="7" fill="#B8864B"/>'
               b'<rect x="51" y="55" width="18" height="10" rx="2" fill="#7A5529"/><path d="M52 60 Q36 68 22 80" fill="none" stroke="#121417" stroke-width="1.5"/>'
               b'<circle cx="22" cy="80" r="5" fill="#121417"/><path d="M68 60 Q84 54 99 42" fill="none" stroke="#121417" stroke-width="1.5"/>'
               b'<circle cx="99" cy="42" r="5" fill="#121417"/></svg>')
MAX_LIST = 3000                  # rows sent for one folder / search / playlist
ART_CACHE = 200                  # cover pictures kept in memory


class PlayerError(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def as_list(v):
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def first(v):
    v = as_list(v)
    return str(v[0]) if v else ""


def song_dict(e):
    """An MPD song entry -> what the page needs."""
    f = e.get("file", "")
    dur = num(e.get("duration"), num(str(e.get("time", "0")).split(":")[-1]))
    return {"uri": f, "title": first(e.get("title")) or os.path.basename(f), "artist": first(e.get("artist")) or first(e.get("albumartist")),
            "album": first(e.get("album")), "duration": dur, "track": first(e.get("track")),
            "id": int(e["id"]) if "id" in e else None, "pos": int(e["pos"]) if "pos" in e else None,
            "format": first(e.get("format"))}


def vals(res, tag):
    """The values of a `list` answer (python-mpd2 gives plain strings or {tag: value} dicts), empty ones dropped."""
    out = []
    for r in res or []:
        v = r.get(tag) if isinstance(r, dict) else r
        if v:
            out.append(str(v))
    return out


def sniff(data):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:3] == b"GIF":
        return "image/gif"
    return "application/octet-stream"


class Hub:
    """Pushes events to every open page."""

    def __init__(self):
        self.lock = threading.Lock()
        self.subs = set()

    def subscribe(self):
        q = pyqueue.Queue(maxsize=200)
        with self.lock:
            self.subs.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subs.discard(q)

    def publish(self, event, data):
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait((event, data))
            except pyqueue.Full:                                  # a stuck page: it will resync when it reconnects
                with self.lock:
                    self.subs.discard(q)


class Player:
    def __init__(self, host, port=6600, password="", pathmap=None, suggest=None, rec_ids=None, moode_web=None,
                 client_factory=None, helper=None, starter=None, renderers=None):
        self.host, self.port, self.password = host, int(port), password or ""
        self.pathmap = pathmap
        self.starter = starter                       # state.starter(exclude) -> (code, body): a first song when nothing is queued
        self.renderers = renderers or renderers_mod.Renderers(base_url=(f"http://{host}" if host else ""))   # AirPlay, Spotify ... streaming now?
        self._rend_seen = None
        self.suggest = suggest                       # state.suggest(context, k, exclude, source) -> (code, body)
        self.rec_ids = rec_ids or (lambda: set())    # MPD song ids that the recommender queued
        self.helper = helper                         # moode_helper.Helper: feedback, auto-queue switch, scores
        self._upnext = (None, None)                  # (song id, queue version) -> the last answer
        self.moode_web = moode_web if moode_web is not None else (f"http://{host}" if host else None)
        self.factory = client_factory or MPDClient
        self.lock = threading.RLock()
        self.c = None
        self.hub = Hub()
        self.connected = False
        self.art = OrderedDict()
        self.art_lock = threading.Lock()
        self.art_conn_lock = threading.Lock()        # cover art has its own MPD connection: reading a picture out of a big
        self.art_c = None                            # file on a slow NAS must never hold up play/skip/queue commands
        self.stop = threading.Event()
        self.last_status = None

    # ------------------------------------------------------------------------------------------ connection
    def _connect(self):
        c = self.factory()
        c.timeout = 15
        c.connect(self.host, self.port)
        if self.password:
            c.password(self.password)
        return c

    def _do(self, fn):
        """Run fn(client) on the command connection; reconnect once if it dropped."""
        with self.lock:
            for attempt in (0, 1):
                try:
                    if self.c is None:
                        self.c = self._connect()
                        self.connected = True
                    return fn(self.c)
                except (MPDConnectionError, OSError, BrokenPipeError):
                    try:
                        if self.c is not None:
                            self.c.disconnect()
                    except Exception:
                        pass
                    self.c = None
                    self.connected = False
                    if attempt:
                        raise PlayerError("cannot reach the player (MPD)", 503)
                except CommandError as e:
                    raise PlayerError(str(e).split("} ")[-1] or "the player refused that", 400)

    def _do_art(self, fn):
        """Like _do, on the separate cover-art connection."""
        with self.art_conn_lock:
            for attempt in (0, 1):
                try:
                    if self.art_c is None:
                        self.art_c = self._connect()
                        self.art_c.timeout = 30
                    return fn(self.art_c)
                except (MPDConnectionError, OSError, BrokenPipeError):
                    try:
                        if self.art_c is not None:
                            self.art_c.disconnect()
                    except Exception:
                        pass
                    self.art_c = None
                    if attempt:
                        raise PlayerError("cannot reach the player (MPD)", 503)
                except CommandError as e:
                    raise PlayerError(str(e).split("} ")[-1] or "no picture", 404)

    def start(self):
        threading.Thread(target=self._idle_loop, name="player-idle", daemon=True).start()
        threading.Thread(target=self._renderer_loop, name="player-renderer", daemon=True).start()

    def _renderer_loop(self):
        """moOde's renderer flags change without MPD noticing: look every couple of seconds, and push the state to the
        page when a renderer starts or ends."""
        while not self.stop.is_set():
            self._renderer_tick()
            self.stop.wait(2.0 if self.renderers.known is not False else 30.0)

    def _renderer_tick(self):
        try:
            cur = self.renderers.status()
            key = (cur.get("active"), cur.get("kind"))
            if self._rend_seen is not None and key != self._rend_seen and self.connected:
                self.hub.publish("status", self.state())
            self._rend_seen = key
        except Exception as e:                                    # never let a look at the flags stop anything
            log.debug("renderer check skipped: %s", e)

    def _idle_loop(self):
        backoff = 1
        while not self.stop.is_set():
            c = None
            try:
                c = self._connect()
                backoff = 1
                self.hub.publish("hello", self.state())
                while not self.stop.is_set():
                    changed = c.idle()
                    if not changed:                               # (a player that answers idle at once: do not spin)
                        self.stop.wait(0.5)
                    self._changed(set(changed))
            except Exception as e:                                # the player is away or restarting: try again
                log.debug("idle connection lost: %s", e)
                self.connected = False
                self.hub.publish("offline", {"connected": False})
            finally:
                try:
                    if c is not None:
                        c.disconnect()
                except Exception:
                    pass
            self.stop.wait(backoff)
            backoff = min(backoff * 2, 15)

    def _changed(self, subsystems):
        if subsystems & {"player", "mixer", "options", "playlist", "update", "output"}:
            self.hub.publish("status", self.state())
        if "playlist" in subsystems:
            self.hub.publish("queue", {"version": (self.last_status or {}).get("playlist")})
        if "stored_playlist" in subsystems:
            self.hub.publish("playlists", {})
        if "database" in subsystems:
            self.hub.publish("library", {})

    # ------------------------------------------------------------------------------------------ state
    def state(self):
        def read(c):
            return c.status(), c.currentsong()
        st, cur = self._do(read)
        self.last_status = st
        vol = st.get("volume")
        out = {
            "connected": True, "ts": time.time(), "state": st.get("state", "stop"),
            "volume": int(vol) if vol not in (None, "-1") else None,        # none: fixed volume / no mixer
            "repeat": st.get("repeat") == "1", "random": st.get("random") == "1", "single": st.get("single") in ("1", "oneshot"),
            "consume": st.get("consume") == "1", "elapsed": num(st.get("elapsed")), "duration": num(st.get("duration")),
            "pos": int(st["song"]) if "song" in st else None, "songid": int(st["songid"]) if "songid" in st else None,
            "length": int(st.get("playlistlength", 0)), "version": st.get("playlist"), "audio": st.get("audio", ""),
            "bitrate": st.get("bitrate", ""), "updating": "updating_db" in st,
            "song": song_dict(cur) if cur else None,
            "renderer": self.renderers.status(),
        }
        if out["song"] and out["duration"]:
            out["song"]["duration"] = out["duration"]
        return out

    def queue(self):
        rec = {str(i) for i in self.rec_ids()}
        entries = self._do(lambda c: c.playlistinfo())
        out = []
        for e in entries[:20000]:
            d = song_dict(e)
            d["rec"] = str(d["id"]) in rec
            out.append(d)
        return out

    # ------------------------------------------------------------------------------------------ commands
    def command(self, b):
        cmd = b.get("cmd")
        started = {}
        rend = self.renderers.status() if cmd in ("play", "toggle", "volume") else {}
        if rend.get("active") and cmd == "volume":
            raise PlayerError(f"{rend['name']} is streaming: the volume is set on the sending device.", 409)
        def run(c):
            if cmd in ("play", "toggle"):
                st = c.status()
                if st.get("state") not in ("play", "pause") and int(st.get("playlistlength", 0) or 0) == 0:
                    if rend.get("active"):                     # do not talk over a phone's stream with a random pick
                        raise PlayerError(f"{rend['name']} is streaming. Disconnect it first, or stop it on the sending device.", 409)
                    started.update(self._start_something(c))          # nothing is queued: pick a song instead of doing nothing
                    return
            if cmd == "play":
                c.play()
            elif cmd == "pause":
                c.pause(1)
            elif cmd == "toggle":
                s = c.status().get("state")
                c.pause(1) if s == "play" else (c.pause(0) if s == "pause" else c.play())
            elif cmd == "stop":
                c.stop()
            elif cmd == "next":
                c.next()
            elif cmd == "prev":
                c.previous()
            elif cmd == "seek":
                c.seekcur(f"{max(0.0, num(b.get('seconds'))):.2f}")
            elif cmd == "volume":
                c.setvol(max(0, min(100, int(num(b.get("volume"))))))
            elif cmd in ("repeat", "random", "consume"):
                getattr(c, cmd)(1 if b.get("on") else 0)
            elif cmd == "single":
                c.single(1 if b.get("on") else 0)
            elif cmd == "playid":
                c.playid(int(b["id"]))
            elif cmd == "playpos":
                c.play(int(b["pos"]))
            else:
                raise PlayerError(f"unknown command '{cmd}'")
        self._do(run)
        return dict({"ok": True}, **({"started": started} if started else {}))

    def _start_something(self, c):
        """Play was pressed with an empty queue: queue one song from the recommender's starter and play it."""
        if self.starter is None or self.pathmap is None:
            raise PlayerError("The queue is empty. Add songs from the Library, or play an album.")
        seen = list(getattr(self.helper, "history", None) or [])[-30:]            # not what was just played
        code, out = self.starter(seen)
        if code != 200 or not out.get("tracks"):
            raise PlayerError(out.get("message") or "The queue is empty and there is nothing to start with yet.", code if code != 200 else 404)
        for t in out["tracks"]:
            uri = self.pathmap.to_uri(t["rel_path"], c)
            if not uri:
                continue
            try:
                new = c.addid(uri)
            except CommandError:
                continue
            c.playid(int(new["id"] if isinstance(new, dict) else new))
            return {"title": t["title"], "artist": t["artist"], "how": out.get("how", "random")}
        raise PlayerError("The queue is empty, and the player has none of the songs picked to start with.", 404)

    def renderer_action(self, b):
        if b.get("action") != "disconnect":
            raise PlayerError("unknown renderer action")
        cur = self.renderers.status(fresh=True)
        if not cur.get("active"):
            raise PlayerError("No renderer is streaming now.", 409)
        if not cur.get("can_disconnect"):
            raise PlayerError(f"{cur['name']} cannot be disconnected from here. Stop it on the sending device.", 400)
        try:
            self.renderers.disconnect(cur["kind"])
        except renderers_mod.DisconnectError as e:
            raise PlayerError(str(e), e.code)
        return {"ok": True}

    def queue_action(self, b):
        action, uris, ids = b.get("action"), [u for u in as_list(b.get("uris")) if isinstance(u, str) and u], as_list(b.get("ids"))
        def run(c):
            if action in ("add", "addplay", "replace", "playnext"):
                dirs = [d for d in as_list(b.get("dirs")) if isinstance(d, str) and d]
                if not uris and not dirs:
                    raise PlayerError("nothing to add")
                if action == "replace":
                    c.clear()
                st = c.status()
                cur = int(st["song"]) if "song" in st and st.get("state") != "stop" else None
                start_len = int(st.get("playlistlength", 0)) if action != "replace" else 0
                songs = list(uris)
                if action == "playnext":                      # folders too: their songs go right after the current one
                    for d in dirs:
                        songs += [e["file"] for e in c.find("base", d)]
                first_new, count = None, 0
                for i, u in enumerate(songs):
                    if action == "playnext":
                        new = c.addid(u, (cur + 1 + i) if cur is not None else i)
                    else:
                        new = c.addid(u)
                    first_new = first_new if first_new is not None else (new["id"] if isinstance(new, dict) else new)
                    count += 1
                if action != "playnext":
                    for d in dirs:
                        c.add(d)
                        count += 1
                if action in ("addplay", "replace"):
                    if first_new is not None:
                        c.playid(int(first_new))
                    else:
                        c.play(start_len)
                return {"ok": True, "added": count}
            if action == "remove":
                for i in ids:
                    c.deleteid(int(i))
                return {"ok": True}
            if action == "clear":
                c.clear()
                return {"ok": True}
            if action == "move":
                c.moveid(int(b["id"]), int(b["to"]))
                return {"ok": True}
            if action == "shuffle":
                c.shuffle()
                return {"ok": True}
            raise PlayerError(f"unknown action '{action}'")
        return self._do(run)

    # ------------------------------------------------------------------------------------------ browse and search
    def browse(self, path):
        path = (path or "").strip("/")
        entries = self._do(lambda c: c.lsinfo(path) if path else c.lsinfo())
        dirs, files, lists = [], [], []
        for e in entries[:MAX_LIST]:
            if "directory" in e:
                dirs.append({"uri": e["directory"], "name": os.path.basename(e["directory"])})
            elif "file" in e:
                files.append(song_dict(e))
            elif "playlist" in e:
                lists.append({"name": e["playlist"]})
        key = lambda x: x["name"].lower()
        dirs.sort(key=key)
        return {"path": path, "dirs": dirs, "files": files, "playlists": lists, "truncated": len(entries) > MAX_LIST}

    def search(self, q, by="any"):
        q = (q or "").strip()
        if len(q) < 2:
            return {"songs": []}
        by = by if by in ("any", "artist", "album", "title") else "any"
        def run(c):
            res = list(c.search(by, q))
            if by in ("any", "title"):
                # a song with no title tag is shown under its file name, but MPD's tag search cannot see file names:
                # look there too, in the name itself (not the folders, which would match nearly every song)
                seen = {e.get("file") for e in res}
                needle = q.casefold()
                for e in c.search("file", q):
                    f = e.get("file", "")
                    if f not in seen and needle in os.path.splitext(os.path.basename(f))[0].casefold():
                        seen.add(f)
                        res.append(e)
            return res
        res = self._do(run)
        return {"songs": [song_dict(e) for e in res[:500]], "truncated": len(res) > 500}

    def library(self, kind, artist="", album=""):
        def run(c):
            if kind == "artists":
                names = vals(c.list("albumartist"), "albumartist") or vals(c.list("artist"), "artist")
                return {"artists": sorted(set(names), key=str.lower)}
            if kind == "albums":
                if artist:
                    res = c.list("album", "albumartist", artist) or c.list("album", "artist", artist)
                else:
                    res = c.list("album")
                return {"albums": sorted(set(vals(res, "album")), key=str.lower)}
            if kind == "tracks":
                args = ["album", album] + (["albumartist", artist] if artist else [])
                res = c.find(*args)
                songs = [song_dict(e) for e in res[:MAX_LIST]]
                songs.sort(key=lambda s: (int(s["track"].split("/")[0]) if s["track"].split("/")[0].isdigit() else 999, s["title"].lower()))
                return {"songs": songs}
            raise PlayerError("unknown list")
        return self._do(run)

    # ------------------------------------------------------------------------------------------ playlists
    def playlists(self, name=None):
        if name:
            res = self._do(lambda c: c.listplaylistinfo(name))
            return {"name": name, "songs": [song_dict(e) for e in res[:MAX_LIST]]}
        res = self._do(lambda c: c.listplaylists())
        return {"playlists": sorted([{"name": r["playlist"]} for r in res], key=lambda r: r["name"].lower())}

    def playlist_action(self, b):
        action, name = b.get("action"), (b.get("name") or "").strip()
        if not name or "/" in name or len(name) > 120:
            raise PlayerError("give the playlist a name (no slashes)")
        def run(c):
            if action == "save":
                if b.get("replace"):
                    try:
                        c.rm(name)
                    except CommandError:
                        pass
                c.save(name)
            elif action == "load":
                if b.get("mode") == "replace":
                    c.clear()
                c.load(name)
                if b.get("mode") == "replace" and b.get("play"):
                    c.play(0)
            elif action == "rename":
                new = (b.get("to") or "").strip()
                if not new or "/" in new:
                    raise PlayerError("give the new name")
                c.rename(name, new)
            elif action == "delete":
                c.rm(name)
            elif action == "add":
                for u in [u for u in as_list(b.get("uris")) if isinstance(u, str) and u]:
                    c.playlistadd(name, u)
            elif action == "remove":
                c.playlistdelete(name, int(b["pos"]))
            else:
                raise PlayerError(f"unknown action '{action}'")
            return {"ok": True}
        try:
            return self._do(run)
        except PlayerError as e:
            if action == "save" and "xists" in str(e):
                raise PlayerError(f"A playlist called '{name}' already exists.", 409)
            raise

    # ------------------------------------------------------------------------------------------ cover art
    def art_for(self, uri):
        """-> (bytes, mime) or None. Album art is the same for a whole folder, so it is cached per folder."""
        key = os.path.dirname(uri) or uri
        with self.art_lock:
            hit = self.art.get(key)
            if hit is not None:
                self.art.move_to_end(key)
                if hit[0]:
                    return hit[0], hit[1]
                if time.time() - hit[2] < 600:                    # no picture: do not ask again for a while
                    return None
        data = None
        # 1. a cover.jpg beside the songs (MPD: quick); 2. the picture inside the file, read here (a few KB, see covers.py);
        # 3. MPD's readpicture only when the file cannot be reached from here and is not a WAV or AIFF (it reads the whole file)
        path = covers.music_path(uri) if covers.available() else None
        for name in ("albumart", "file", "readpicture"):
            if name == "file":
                got = covers.embedded(path) if path else None
                if got:
                    data = got
                    break
                continue
            if name == "readpicture" and (path or os.path.splitext(uri)[1].lower() in (".wav", ".aif", ".aiff")):
                continue
            try:
                r = self._do_art(lambda c: getattr(c, name)(uri))
                if r and r.get("binary"):
                    data = bytes(r["binary"])
                    break
            except (PlayerError, CommandError, TypeError):
                continue
        if not data and self.moode_web:
            try:
                url = f"{self.moode_web}/coverart.php/{urllib.parse.quote(uri)}"
                with urllib.request.urlopen(url, timeout=3) as resp:
                    body = resp.read(4_000_000)
                    if resp.headers.get_content_type().startswith("image/") and len(body) > 2000:
                        data = body
            except (urllib.error.URLError, OSError, ValueError):
                pass
        with self.art_lock:
            self.art[key] = (data, sniff(data) if data else "", time.time())
            while len(self.art) > ART_CACHE:
                self.art.popitem(last=False)
        return (data, sniff(data)) if data else None

    # ------------------------------------------------------------------------------------------ recommender
    def similar(self, b):
        if self.suggest is None or self.pathmap is None:
            raise PlayerError("the recommender is not available", 503)
        uri = b.get("uri") or ""
        rel = self.pathmap.to_rel(uri)
        if not rel:
            raise PlayerError("that song is not in the recommender's library", 404)
        code, out = self.suggest([rel], int(b.get("count") or 8), [], source="player")
        if code != 200:
            raise PlayerError(out.get("message") or "the recommender has no answer yet", code)
        def run(c):
            st = c.status()
            cur = int(st["song"]) if "song" in st and st.get("state") != "stop" else None
            n = 0
            first_new = None
            for t in out["tracks"]:
                u = self.pathmap.to_uri(t["rel_path"], c)
                if not u:
                    continue
                try:
                    new = c.addid(u, (cur + 1 + n) if cur is not None else n) if b.get("next", True) else c.addid(u)
                except CommandError:
                    continue
                first_new = first_new if first_new is not None else (new["id"] if isinstance(new, dict) else new)
                n += 1
            if b.get("play") and first_new is not None:
                c.playid(int(first_new))
            return {"ok": True, "added": n}
        return self._do(run)


    # ------------------------------------------------------------------------------------------ recommendations
    @staticmethod
    def _reason(cur, s):
        same = lambda a, b: bool(a) and bool(b) and a.strip().casefold() == b.strip().casefold()
        if same(cur.get("album"), s.get("album")):
            return "Same album, similar sound"
        if same(cur.get("artist"), s.get("artist")):
            return "Same artist, similar sound"
        return "Sounds like the song playing now"

    def upnext(self, k=3):
        """The songs the recommender has queued after the current one, then fresh picks it would add, each with a
        match score (0-100, from the recommender's own score) and a plain reason."""
        st = self.last_status or {}
        key = (st.get("songid"), st.get("playlist"))
        if key[0] is not None and self._upnext[0] == key:
            return self._upnext[1]
        scores = getattr(self.helper, "score_of", {}) if self.helper else {}
        rec = {str(i) for i in self.rec_ids()}

        def read(c):
            s, cur = c.status(), c.currentsong()
            pos, length = int(s.get("song", -1)), int(s.get("playlistlength", 0))
            ahead = c.playlistinfo(f"{pos + 1}:{min(length, pos + 12)}") if 0 <= pos < length - 1 else []
            return s, cur, ahead
        s, cur, ahead = self._do(read)
        out = {"available": True, "current": song_dict(cur) if cur else None, "queued": [], "more": [], "message": ""}
        if not cur:
            return out
        cd = out["current"]
        for e in ahead:
            if str(e.get("id")) in rec and len(out["queued"]) < k:
                d = song_dict(e)
                sc = scores.get(str(e.get("id")))
                d.update(score=None if sc is None else max(0, min(99, round(sc * 100))), reason=self._reason(cd, d))
                out["queued"].append(d)
        want = k + 1 - len(out["queued"])
        if self.suggest is None or self.pathmap is None:
            out.update(available=False, message="Recommendations are not available here.")
        elif want > 0:
            rel = self.pathmap.to_rel(cd["uri"])
            if not rel:
                out["message"] = "The song playing now is not in the recommender's library."
            else:
                exclude = [r for r in (self.pathmap.to_rel(e.get("file", "")) for e in ahead) if r]
                code, got = self.suggest([rel], want, exclude, source="preview")
                if code != 200:
                    out.update(available=code != 503, message=got.get("message") or "The recommender has no answer yet.")
                else:
                    def uris(c):
                        return [(t, self.pathmap.to_uri(t["rel_path"], c)) for t in got["tracks"]]
                    for t, u in self._do(uris):
                        if u:
                            d = {"uri": u, "title": t["title"] or os.path.basename(u), "artist": t["artist"], "album": t["album"],
                                 "score": max(0, min(99, round(t["score"] * 100)))}
                            d["reason"] = self._reason(cd, d)
                            out["more"].append(d)
        if key[0] is not None:
            self._upnext = (key, out)
        return out

    def feedback(self, b):
        """More / less like this. The learning counts "less" like an early skip and "more" like a finished song;
        "less" also skips to the next song, "more" queues similar songs after this one."""
        kind = b.get("kind")
        if kind not in ("more", "less"):
            raise PlayerError("kind must be 'more' or 'less'")
        st, cur = self._do(lambda c: (c.status(), c.currentsong()))
        uri = b.get("uri") or (cur or {}).get("file", "")
        if not uri:
            raise PlayerError("nothing is playing")
        rel = self.pathmap.to_rel(uri) if self.pathmap else None
        learned = False
        if self.helper is not None and rel:
            self.helper.feedback(kind, rel)
            learned = True
        added = 0
        if kind == "less":
            if cur and cur.get("file") == uri and st.get("state") in ("play", "pause"):
                self._do(lambda c: c.next())
        elif self.suggest is not None:
            try:
                added = self.similar({"uri": uri, "next": True, "count": 4}).get("added", 0)
            except PlayerError:
                pass
        self._upnext = (None, None)
        return {"ok": True, "learned": learned, "added": added}

    def auto(self, b=None):
        if self.helper is None:
            return {"available": False, "on": False}
        if b is not None and "on" in b:
            self.helper.set_auto(bool(b["on"]))
        return {"available": True, "on": bool(self.helper.auto)}


# ------------------------------------------------------------------------------------------------ HTTP glue
def handle(player, method, path, query, body):
    """-> (status code, payload, content type). payload is a dict (JSON) or bytes."""
    if player is None:
        return 503, {"message": "the player is not set up (MPD_HOST is empty)"}, "application/json"
    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
    try:
        if method == "GET":
            if path == "state":
                return 200, player.state(), "application/json"
            if path == "queue":
                return 200, {"queue": player.queue()}, "application/json"
            if path == "browse":
                return 200, player.browse(q.get("path", "")), "application/json"
            if path == "search":
                return 200, player.search(q.get("q", ""), q.get("by", "any")), "application/json"
            if path == "library":
                return 200, player.library(q.get("kind", "artists"), q.get("artist", ""), q.get("album", "")), "application/json"
            if path == "playlists":
                return 200, player.playlists(q.get("name")), "application/json"
            if path == "upnext":
                return 200, player.upnext(), "application/json"
            if path == "auto":
                return 200, player.auto(), "application/json"
            if path == "art":
                got = player.art_for(q.get("uri", ""))
                if not got:
                    if q.get("ph"):                      # thumbnails ask for the brand mark rather than a 404
                        return 200, PLACEHOLDER, "image/svg+xml"
                    return 404, b"", "image/png"
                return 200, got[0], got[1]
        elif method == "POST":
            if path == "cmd":
                return 200, player.command(body), "application/json"
            if path == "queue":
                return 200, player.queue_action(body), "application/json"
            if path == "playlist":
                return 200, player.playlist_action(body), "application/json"
            if path == "similar":
                return 200, player.similar(body), "application/json"
            if path == "feedback":
                return 200, player.feedback(body), "application/json"
            if path == "auto":
                return 200, player.auto(body), "application/json"
            if path == "renderer":
                return 200, player.renderer_action(body), "application/json"
        return 404, {"message": "not found"}, "application/json"
    except PlayerError as e:
        return e.code, {"message": str(e)}, "application/json"
    except (KeyError, ValueError, TypeError) as e:
        return 400, {"message": f"bad request ({e})"}, "application/json"
