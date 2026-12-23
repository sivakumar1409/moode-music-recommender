"""A small but real MPD server (speaks the protocol on a local port) for the player tests: library with tags,
queue, playback state, playlists, options, idle, cover art. Not a full MPD, just what the player page uses."""
import os
import shlex
import socketserver
import threading
import time


class FakeMPD:
    def __init__(self, songs, covers=None):
        """songs: [{file, title, artist, album, albumartist, track, duration}]; covers: {folder: bytes}"""
        self.cv = threading.Condition()
        self.songs = {s["file"]: s for s in songs}
        self.outputs = [["ALSA Default", "alsa", True], ["ALSA Bluetooth", "alsa", False], ["HTTP Server", "httpd", True]]
        self.covers = covers or {}
        self.queue = []                       # [{"id": int, "file": uri}]
        self.next_id = 100
        self.pos, self.state, self.elapsed = 0, "stop", 0.0
        self.volume = 50
        self.opts = {"repeat": 0, "random": 0, "single": 0, "consume": 0}
        self.version = 1
        self.playlists = {}                   # name -> [uri]
        self.events = []                      # (index, subsystem)
        self.fixed_volume = False
        self.fail_next = None
        self.streams, self.gain, self.xfade, self.error = {}, "auto", 0, None      # http songs; ReplayGain; crossfade; last error
        self.commands = []                    # log of every command received

    # ---- model helpers (called with self.cv held)
    def emit(self, *subs):
        for s in subs:
            self.events.append(s)
        self.cv.notify_all()

    def song_lines(self, uri, pos=None, qid=None):
        s = self.songs.get(uri) or self.streams.get(uri, {"file": uri})
        out = [("file", uri)]
        for k, tag in (("Title", "title"), ("Artist", "artist"), ("Album", "album"), ("AlbumArtist", "albumartist"),
                       ("Track", "track")):
            if s.get(tag):
                out.append((k, s[tag]))
        if s.get("format"):
            out.append(("Format", s["format"]))
        out.append(("duration", s.get("duration", 180.0)))
        if pos is not None:
            out += [("Pos", pos), ("Id", qid)]
        return out

    def current(self):
        if self.state != "stop" and 0 <= self.pos < len(self.queue):
            return self.queue[self.pos]
        return None

    def set_state(self, state, pos=None, elapsed=0.0):
        self.state = state
        if pos is not None:
            self.pos = pos
        self.elapsed = elapsed
        self.emit("player")

    def handle(self, cmd, a):
        """-> list of (key, value) lines; may raise ValueError('message') for an ACK"""
        self.commands.append((cmd, *a))
        if self.fail_next == cmd:
            self.fail_next = None
            raise ValueError("forced failure")
        out = []
        if cmd == "status":
            out = [("repeat", self.opts["repeat"]), ("random", self.opts["random"]), ("single", self.opts["single"]),
                   ("consume", self.opts["consume"]), ("playlist", self.version), ("playlistlength", len(self.queue)),
                   ("state", self.state), ("audio", "44100:16:2")]
            if not self.fixed_volume:
                out.insert(0, ("volume", self.volume))
            cur = self.current()
            if cur:
                out += [("song", self.pos), ("songid", cur["id"]), ("elapsed", self.elapsed),
                        ("duration", self.songs.get(cur["file"], {}).get("duration", 180.0))]
            if self.xfade:
                out.append(("xfade", self.xfade))
            if self.error:
                out.append(("error", self.error))
        elif cmd == "currentsong":
            cur = self.current()
            if cur:
                out = self.song_lines(cur["file"], self.pos, cur["id"])
        elif cmd == "playlistinfo":
            for i, q in enumerate(self.queue):
                out += self.song_lines(q["file"], i, q["id"])
        elif cmd == "add":
            n = 0
            for f in sorted(self.songs):
                if f == a[0] or f.startswith(a[0].rstrip("/") + "/"):
                    self.queue.append({"id": self.next_id, "file": f})
                    self.next_id += 1
                    n += 1
            if not n:
                raise ValueError("No such directory")
            self.version += 1
            self.emit("playlist")
        elif cmd == "outputs":
            for i, (name, plugin, on) in enumerate(self.outputs):
                out += [("outputid", i), ("outputname", name), ("plugin", plugin), ("outputenabled", int(on))]
        elif cmd in ("enableoutput", "disableoutput"):
            self.outputs[int(a[0])][2] = cmd == "enableoutput"
        elif cmd == "update":                  # reads the test's own music folder, like MPD does
            top = os.environ.get("MUSICREC_MPD_MUSIC_DIR")
            for d, _, names in os.walk(os.path.join(top, a[0] if a else "")) if top else ():
                for n in names:
                    uri = os.path.relpath(os.path.join(d, n), top)
                    self.songs.setdefault(uri, {"file": uri, "title": n, "duration": 31.3})
            out.append(("updating_db", 1))
        elif cmd == "addid":
            uri = a[0]
            if uri.startswith("http://"):
                self.streams.setdefault(uri, {"file": uri, "duration": 31.3})
            elif uri not in self.songs:
                raise ValueError("No such song")
            entry = {"id": self.next_id, "file": uri}
            self.next_id += 1
            at = int(a[1]) if len(a) > 1 else len(self.queue)
            self.queue.insert(at, entry)
            if self.state != "stop" and at <= self.pos and len(self.queue) > 1:
                self.pos += 1                  # the song that is playing stays the one playing
            self.version += 1
            self.emit("playlist")
            out = [("Id", entry["id"])]
        elif cmd == "deleteid":
            for k, q in enumerate(self.queue):
                if q["id"] == int(a[0]):
                    del self.queue[k]
                    if k < self.pos:
                        self.pos -= 1
                    self.version += 1
                    self.emit("playlist")
                    break
            else:
                raise ValueError("No such song")
        elif cmd == "clear":
            self.queue, self.pos = [], 0
            self.state, self.elapsed = "stop", 0.0
            self.version += 1
            self.emit("playlist", "player")
        elif cmd == "moveid":
            i = next(k for k, q in enumerate(self.queue) if q["id"] == int(a[0]))
            self.queue.insert(int(a[1]), self.queue.pop(i))
            self.version += 1
            self.emit("playlist")
        elif cmd == "shuffle":
            self.queue.reverse()
            self.version += 1
            self.emit("playlist")
        elif cmd == "play":
            if a:
                self.set_state("play", int(a[0]))
            else:
                self.set_state("play", self.pos if self.state != "stop" else 0, self.elapsed if self.state == "pause" else 0.0)
        elif cmd == "playid":
            k = next((k for k, q in enumerate(self.queue) if q["id"] == int(a[0])), None)
            if k is None:
                raise ValueError("No such song")
            self.set_state("play", k)
        elif cmd == "pause":
            if self.state in ("play", "pause"):
                self.set_state("pause" if a[0] == "1" else "play", elapsed=self.elapsed)
        elif cmd == "stop":
            self.set_state("stop")
        elif cmd == "next":
            if self.pos + 1 < len(self.queue):
                self.set_state("play", self.pos + 1)
            else:
                self.set_state("stop")
        elif cmd == "previous":
            self.set_state("play", max(0, self.pos - 1))
        elif cmd == "seekcur":
            self.elapsed = float(a[0])
            self.emit("player")
        elif cmd == "setvol":
            if self.fixed_volume:
                raise ValueError("No mixer")
            self.volume = int(a[0])
            self.emit("mixer")
        elif cmd == "seekid":
            k = next((k for k, q in enumerate(self.queue) if q["id"] == int(a[0])), None)
            if k is None:
                raise ValueError("No such song")
            self.set_state("play", k, float(a[1]))
        elif cmd == "addtagid":
            uri = next(q["file"] for q in self.queue if q["id"] == int(a[0]))
            if uri not in self.streams:
                raise ValueError("Cannot edit tags of local file")
            self.streams[uri][a[1].lower()] = a[2]
        elif cmd == "crossfade":
            self.xfade = int(a[0])
            self.emit("options")
        elif cmd == "replay_gain_status":
            out = [("replay_gain_mode", self.gain)]
        elif cmd == "replay_gain_mode":
            self.gain = a[0]
            self.emit("options")
        elif cmd == "clearerror":
            self.error = None
        elif cmd in self.opts:
            self.opts[cmd] = a[0] if a[0] == "oneshot" else int(a[0])
            self.emit("options")
        elif cmd == "lsinfo":
            d = a[0].strip("/") if a else ""
            dirs, files = set(), []
            for f in sorted(self.songs):
                if d and not f.startswith(d + "/"):
                    continue
                rest = f[len(d) + 1:] if d else f
                if "/" in rest:
                    dirs.add((d + "/" if d else "") + rest.split("/")[0])
                else:
                    files.append(f)
            out += [("directory", x) for x in sorted(dirs)]
            for f in files:
                out += self.song_lines(f)
            if not d:
                out += [("playlist", n) for n in sorted(self.playlists)]
        elif cmd in ("search", "find"):
            pairs = [(a[i].lower(), a[i + 1]) for i in range(0, len(a) - 1, 2)]
            for f, s in sorted(self.songs.items()):
                ok = True
                for tag, val in pairs:
                    if tag == "base":
                        ok &= f.startswith(val.rstrip("/") + "/")
                        continue
                    hay = " ".join(str(s.get(t, "")) for t in ("title", "artist", "album", "albumartist")) if tag == "any" else str(s.get(tag, ""))   # like MPD: "any" is every tag, not the file name
                    ok &= (val.lower() in hay.lower()) if cmd == "search" else (hay == val)
                if ok:
                    out += self.song_lines(f)
        elif cmd == "list":
            tag = a[0].lower()
            pairs = [(a[i].lower(), a[i + 1]) for i in range(1, len(a) - 1, 2)]
            seen = []
            for s in self.songs.values():
                if all(str(s.get(t, "")) == v for t, v in pairs) and s.get(tag) and s[tag] not in seen:
                    seen.append(s[tag])
            out = [({"albumartist": "AlbumArtist"}.get(tag, tag.capitalize()), v) for v in seen]
        elif cmd == "listplaylists":
            for n in sorted(self.playlists):
                out += [("playlist", n), ("Last-Modified", "2026-01-01T00:00:00Z")]
        elif cmd == "listplaylistinfo":
            if a[0] not in self.playlists:
                raise ValueError("No such playlist")
            for u in self.playlists[a[0]]:
                out += self.song_lines(u)
        elif cmd == "save":
            if a[0] in self.playlists:
                raise ValueError("Playlist already exists")
            self.playlists[a[0]] = [q["file"] for q in self.queue]
            self.emit("stored_playlist")
        elif cmd == "load":
            if a[0] not in self.playlists:
                raise ValueError("No such playlist")
            for u in self.playlists[a[0]]:
                self.queue.append({"id": self.next_id, "file": u})
                self.next_id += 1
            self.version += 1
            self.emit("playlist")
        elif cmd == "rm":
            if a[0] not in self.playlists:
                raise ValueError("No such playlist")
            del self.playlists[a[0]]
            self.emit("stored_playlist")
        elif cmd == "rename":
            self.playlists[a[1]] = self.playlists.pop(a[0])
            self.emit("stored_playlist")
        elif cmd == "playlistadd":
            self.playlists.setdefault(a[0], []).append(a[1])
            self.emit("stored_playlist")
        elif cmd == "playlistdelete":
            del self.playlists[a[0]][int(a[1])]
            self.emit("stored_playlist")
        elif cmd in ("ping", "password", "close"):
            pass
        else:
            raise ValueError(f"unknown command {cmd}")
        return out


def serve(mpd):
    class H(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"OK MPD 0.23.5\n")
            cursor = None
            for raw in self.rfile:
                parts = shlex.split(raw.decode().strip())
                if not parts:
                    continue
                cmd, args = parts[0], parts[1:]
                if cmd == "close":
                    return
                try:
                    with mpd.cv:
                        if cmd == "idle":
                            cursor = len(mpd.events) if cursor is None else cursor
                            deadline = time.time() + 60
                            while len(mpd.events) <= cursor and time.time() < deadline:
                                mpd.cv.wait(0.2)
                            changed = list(dict.fromkeys(mpd.events[cursor:]))
                            cursor = len(mpd.events)
                            self.wfile.write("".join(f"changed: {c}\n" for c in changed).encode() + b"OK\n")
                            continue
                        if cmd in ("albumart", "readpicture"):
                            mpd.commands.append((cmd, *args))
                            end = time.time() + getattr(mpd, "art_delay", 0)      # a slow read; other clients stay served
                            while time.time() < end:
                                mpd.cv.wait(0.05)
                            uri = args[0]
                            data = mpd.covers.get(uri.rsplit("/", 1)[0]) if cmd == "albumart" else None
                            if data is None:
                                if cmd == "albumart":
                                    self.wfile.write(b"ACK [50@0] {albumart} No file exists\n")
                                else:
                                    self.wfile.write(b"OK\n")
                                continue
                            off = int(args[1]) if len(args) > 1 else 0
                            chunk = data[off:off + 8192]
                            self.wfile.write(f"size: {len(data)}\nbinary: {len(chunk)}\n".encode() + chunk + b"\nOK\n")
                            continue
                        if cmd in getattr(mpd, "fail", ()):
                            raise ValueError("simulated failure")
                        end = time.time() + getattr(mpd, "delays", {}).get(cmd, 0)    # a slow answer; other clients stay served
                        while time.time() < end:
                            mpd.cv.wait(0.05)
                        out = mpd.handle(cmd, args)
                    self.wfile.write("".join(f"{k}: {v}\n" for k, v in out).encode() + b"OK\n")
                except ValueError as e:
                    self.wfile.write(f"ACK [50@0] {{{cmd}}} {e}\n".encode())

    class S(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    s = S(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, s.server_address[1]
