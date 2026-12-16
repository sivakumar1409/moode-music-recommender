#!/usr/bin/env python3
"""Saved playlists as taste: reading them from MPD (playlists.py), the switches, and what taste.py does with them.
Needs no real library or player: a small made-up library and the simulated MPD are used.

  python tests/test_playlists.py
"""
import json
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402
import fake_mpd  # noqa: E402
import playlists  # noqa: E402
import server  # noqa: E402
import taste  # noqa: E402

TMP = Path(tempfile.mkdtemp())
config.DATA = TMP
passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


# ---------------------------------------------------------------------------- the switches
print("which playlists count")
check(playlists.default_on("Favorites") and playlists.default_on("best recordings") and playlists.default_on("mid hits"),
      "ordinary playlists start on")
check(not playlists.default_on("Default Playlist") and not playlists.default_on("raja (old)")
      and not playlists.default_on("new best (OLD)"), "'Default Playlist' and '(old)' copies start off")
check(playlists.load_choices() == {}, "nothing is stored until you choose")
playlists.save_choice("raja (old)", True)
playlists.save_choice("mid hits", False)
check(playlists.is_on("raja (old)") and not playlists.is_on("mid hits") and playlists.is_on("Favorites"),
      "your choice wins over the default, and is kept")
check(json.loads((TMP / "playlists.json").read_text())["on"] == {"raja (old)": True, "mid hits": False}, "stored in data/playlists.json")
(TMP / "playlists.json").write_text("{not json")
check(playlists.load_choices() == {}, "a damaged file is ignored")
(TMP / "playlists.json").unlink()


# ---------------------------------------------------------------------------- reading from MPD
print("reading from MPD")
class Map:
    def to_rel(self, uri):
        return uri[len("NAS/"):] if uri.startswith("NAS/") else None

SONGS = [{"file": f"NAS/Album{a}/{t:02d} Song.flac", "title": f"Song {a}{t}", "artist": "X", "album": f"Album{a}",
          "albumartist": "X", "track": t, "duration": 200.0} for a in "AB" for t in range(1, 5)]
mpd = fake_mpd.FakeMPD(SONGS)
mpd.playlists = {
    "best": ["NAS/AlbumA/01 Song.flac", "NAS/AlbumA/02 Song.flac", "NAS/AlbumA/01 Song.flac", "http://radio.example/stream",
             "OSDISK/Stereo Test/tone.wav"],
    "Default Playlist": ["http://radio.example/a", "http://radio.example/b"],
    "empty": [],
}
srv, port = fake_mpd.serve(mpd)
src = playlists.Source("127.0.0.1", port, "", Map(), ttl=0.3)
d = src.get()
check(set(d) == {"best", "Default Playlist", "empty"}, "every saved playlist is found")
check(d["best"]["rel"] == ["AlbumA/01 Song.flac", "AlbumA/02 Song.flac"],
      "songs are mapped to library paths, in order; a repeat, a radio stream and an outside file are left out")
check(d["best"]["entries"] == 5 and d["best"]["streams"] == 1, "it reports how many entries and streams there were")
check(d["Default Playlist"]["rel"] == [] and d["Default Playlist"]["streams"] == 2 and d["empty"]["rel"] == [],
      "a playlist of radio stations has no songs")
n_cmds = len(mpd.commands)
src.get()
check(len(mpd.commands) == n_cmds, "a second reading within the time limit does not ask MPD again")
check(src.peek() is d, "peek() never asks MPD")
mpd.playlists["new one"] = ["NAS/AlbumB/03 Song.flac"]
time.sleep(0.4)
check("new one" in src.get(), "a playlist created later is picked up")
srv.shutdown()
srv.server_close()
time.sleep(0.2)
time.sleep(0.4)
check("new one" in src.get() and not src.ok, "MPD away: the last reading is kept")
dead = playlists.Source("127.0.0.1", port, "", Map(), ttl=0.3)
check(dead.get() == {} and dead.peek() == {}, "MPD away from the start: an empty answer, no crash")


# ---------------------------------------------------------------------------- what taste.py does with them
print("in the taste")
rng = np.random.default_rng(3)
N_PER, D = 60, 24
X = np.vstack([np.eye(D)[w] * 3.0 + rng.normal(size=(N_PER, D)) * 0.9 for w in range(3)])
X = (X / np.linalg.norm(X, axis=1, keepdims=True)).astype(np.float32)
N = len(X)
world = np.repeat([0, 1, 2], N_PER)
artists = [f"artist{w}{i % 6}" for w, i in zip(world, range(N))]
titles = [f"song{i}" for i in range(N)]
rels = [f"lib/w{w}/song{i}.mp3" for w, i in zip(world, range(N))]
index = {taste.nfc(r): i for i, r in enumerate(rels)}
NOW = time.time()


def plays(rows):
    import sqlite3
    path = TMP / "plays.sqlite"
    path.unlink(missing_ok=True)
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE plays(id INTEGER PRIMARY KEY, started REAL, rel_path TEXT, added_by TEXT,
        prev_rel_path TEXT, duration REAL, played REAL, outcome TEXT, hour INTEGER, weekday INTEGER, end_reason TEXT)""")
    for days, i, outcome, played in rows:
        db.execute("INSERT INTO plays(started, rel_path, added_by, duration, played, outcome, hour, weekday) VALUES(?,?,?,?,?,?,?,?)",
                   (NOW - days * 86400, rels[i], "recommender", 200, played, outcome, 12, 2))
    db.commit()
    db.close()


def learn(pl=None, **override):
    (TMP / "taste.json").unlink(missing_ok=True)
    if override:
        (TMP / "taste.json").write_text(json.dumps(override))
    t = taste.Taste()
    return t.compute(X, artists, titles, index, now=NOW, playlists=pl), t.info


plays([])
none, info = learn(None)
check(not none.any() and info["playlists"] == {"lists": 0, "songs": 0}, "without playlists and without plays nothing is learned")
check(not learn({})[0].any(), "an empty set of playlists changes nothing")

world1 = [i for i in range(N) if world[i] == 1]
mine = {"world one": [rels[i] for i in world1[:40]]}
b, info = learn(mine, taste_weight=0)                                  # only the direct lift
check(info["playlists"] == {"lists": 1, "songs": 40}, "the page can report how many playlists and songs count")
check(np.allclose(b[world1[:40]], 0.02) and not b[world1[40:]].any() and not b[world == 0].any(),
      "a song in one playlist gets +0.02; the others get nothing")
two = {"a": [rels[world1[0]], rels[world1[1]]], "b": [rels[world1[0]]], "c": [rels[world1[0]], rels[world1[0]]],
       "d": [rels[world1[0]]]}
b, _ = learn(two, taste_weight=0)
check(abs(b[world1[0]] - 0.04) < 1e-6 and abs(b[world1[1]] - 0.02) < 1e-6,
      "in several playlists counts more, up to a cap; twice in one playlist counts once")
b, _ = learn({"x": [rels[3], "no/such/song.mp3", ""]}, taste_weight=0)
check(b[3] > 0 and (b != 0).sum() == 1, "songs that are not in the library are ignored")

b_on, info = learn(mine)                                               # with the taste profile as well
check(info["taste"] is True, "40 playlist songs are enough to start the taste profile with no plays at all")
check(b_on[world == 1].mean() > b_on[world == 0].mean() + 0.02 and b_on[world == 1].mean() > b_on[world == 2].mean() + 0.02,
      "the taste profile moves toward the sound of the playlist (songs of the same sound world get a lift)")
check(b_on[world1[40:]].mean() > 0, "even songs that are NOT in a playlist but sound like it are lifted")
check(not learn(None)[0].any(), "no playlists: no lift")
check(not learn(mine, enabled=False)[0].any(), "with learning off, playlists change nothing either")

plays([(0.1, world1[0], "skipped", 4)])
b, _ = learn(mine, taste_weight=0, neighbour_skip=0, artist_skip=0, album_skip=0)
check(b[world1[0]] < -0.2, "a song you skipped at once stays pushed down: the playlist does not lift it")
check(abs(b[world1[1]] - 0.02) < 1e-6, "its neighbours in the playlist keep their lift")

plays([(1.0 + k, world1[k], "finished", 198) for k in range(20)])
b, info = learn(mine)
check(info["taste"] is True and np.isfinite(b).all(), "playlists and real plays work together")


# ---------------------------------------------------------------------------- the server side
print("State: which playlists count, the page's list, the switch")
class Src:
    def __init__(self, data):
        self.data = data

    def get(self, force=False):
        return self.data

    def peek(self):
        return self.data

names = [f"Album/{i:03d} Song {i}.flac" for i in range(6)]
s = server.State("test")
s.index = {server.nfc(p): i for i, p in enumerate(names)}
s.rec = SimpleNamespace(g=SimpleNamespace(), bias=np.zeros(6, dtype=np.float32), rng=np.random.default_rng(1))
check(s.playlist_sets() == {} and s.playlist_list() is None, "no player: no playlists, and the page says so")
(TMP / "playlists.json").unlink(missing_ok=True)
s.playlist_src = Src({"best": {"rel": names[:3], "entries": 4, "streams": 1},
                      "Default Playlist": {"rel": names[3:5], "entries": 2, "streams": 0},
                      "far away": {"rel": ["Other/x.flac"], "entries": 1, "streams": 0}})
check(set(s.playlist_sets()) == {"best", "far away"}, "'Default Playlist' does not count unless you switch it on")
lst = s.playlist_list()
check([i["name"] for i in lst["items"]] == ["best", "Default Playlist", "far away"]
      and [i["songs"] for i in lst["items"]] == [3, 2, 0] and [i["on"] for i in lst["items"]] == [True, False, True]
      and lst["items"][0]["streams"] == 1, "the page gets every playlist: songs in the library, radio entries, on or off")
calls = []
s.refresh_taste = lambda: calls.append(1)
ok, msg = s.set_playlist("Default Playlist", True)
check(ok and playlists.is_on("Default Playlist") and "Default Playlist" in s.playlist_sets() and calls == [1],
      "switching one on is kept, counts at once and re-learns")
ok, msg = s.set_playlist("best", False)
check(ok and "best" not in s.playlist_sets() and [i["on"] for i in s.playlist_list()["items"]] == [False, True, True],
      "and off again")
ok, msg = s.set_playlist("nope", True)
check(not ok and "nope" not in playlists.load_choices() and len(calls) == 2, "an unknown name is refused and stores nothing")
s.playlist_src = Src(None)
check(s.playlist_list() == {"items": [], "loading": True}, "before the first reading the page shows that it is loading")

print(f"\nall {len(passed)} checks passed")
