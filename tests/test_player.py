#!/usr/bin/env python3
"""Tests of the player API (player.py) against a small real MPD-protocol server (tests/fake_mpd.py).

  python tests/test_player.py
"""
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_mpd  # noqa: E402
import player as P  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 20000
passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


def wait_for(cond, what, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return
        time.sleep(0.03)
    raise AssertionError(f"timed out waiting for: {what}")


def song(folder, n, title, artist, album, albumartist=None, dur=200.0):
    return {"file": f"NAS/Music/{folder}/{n:02d} {title}.flac", "title": title, "artist": artist, "album": album,
            "albumartist": albumartist or artist, "track": str(n), "duration": dur}


SONGS = [song("Album A", 1, "Alpha", "Ann", "Album A"), song("Album A", 2, "Beta", "Ann", "Album A"),
         song("Album A", 3, "Gamma", "Ann", "Album A"), song("Album B", 1, "Delta", "Bob", "Album B"),
         song("Album B", 2, "Epsilon", "Bob", "Album B"), song("Loose", 1, "Zeta", "", "")]


def main():
    mpd = fake_mpd.FakeMPD(SONGS, covers={"NAS/Music/Album A": PNG})
    srv, port = fake_mpd.serve(mpd)
    rec_ids = set()
    suggestions = []

    def suggest(context, k, exclude, source="api"):
        suggestions.append((context, k, source))
        return 200, {"tracks": [{"rel_path": "Album B/01 Delta.flac", "title": "Delta", "artist": "Bob", "album": "Album B", "score": 0.91},
                                {"rel_path": "Album B/02 Epsilon.flac", "title": "Epsilon", "artist": "Bob", "album": "Album B", "score": 0.84}]}

    class Map:
        def to_rel(self, uri):
            return uri.replace("NAS/Music/", "", 1) if uri.startswith("NAS/Music/") else None

        def to_uri(self, rel, client):
            return "NAS/Music/" + rel

    p = P.Player("127.0.0.1", port, pathmap=Map(), suggest=suggest, rec_ids=lambda: rec_ids, moode_web="")
    events = p.hub.subscribe()
    p.start()
    wait_for(lambda: not events.empty(), "the page's event stream connects (hello)")
    check(events.get()[0] == "hello", "a new listener first gets the full state")

    print("queue and playback")
    uris = [s["file"] for s in SONGS[:3]]
    r = P.handle(p, "POST", "queue", "", {"action": "add", "uris": uris})
    check(r[0] == 200 and r[1]["added"] == 3, "add songs to the queue")
    q = P.handle(p, "GET", "queue", "", None)[1]["queue"]
    check([x["title"] for x in q] == ["Alpha", "Beta", "Gamma"] and q[0]["duration"] == 200.0, "the queue lists them with their tags")
    wait_for(lambda: any(e[0] == "queue" for e in list(events.queue)), "the page is told the queue changed")
    check(P.handle(p, "POST", "cmd", "", {"cmd": "play"})[0] == 200, "play")
    st = P.handle(p, "GET", "state", "", None)[1]
    check(st["state"] == "play" and st["song"]["title"] == "Alpha" and st["pos"] == 0, "now playing is reported")
    wait_for(lambda: any(e[0] == "status" and e[1]["state"] == "play" for e in list(events.queue)), "and pushed to the page")
    P.handle(p, "POST", "cmd", "", {"cmd": "next"})
    check(P.handle(p, "GET", "state", "", None)[1]["song"]["title"] == "Beta", "next")
    P.handle(p, "POST", "cmd", "", {"cmd": "prev"})
    check(P.handle(p, "GET", "state", "", None)[1]["song"]["title"] == "Alpha", "previous")
    P.handle(p, "POST", "cmd", "", {"cmd": "toggle"})
    check(P.handle(p, "GET", "state", "", None)[1]["state"] == "pause", "toggle pauses")
    P.handle(p, "POST", "cmd", "", {"cmd": "toggle"})
    check(P.handle(p, "GET", "state", "", None)[1]["state"] == "play", "and resumes")
    P.handle(p, "POST", "cmd", "", {"cmd": "seek", "seconds": 42.5})
    check(abs(P.handle(p, "GET", "state", "", None)[1]["elapsed"] - 42.5) < 0.01, "seek")
    P.handle(p, "POST", "cmd", "", {"cmd": "volume", "volume": 130})
    check(P.handle(p, "GET", "state", "", None)[1]["volume"] == 100, "volume is kept between 0 and 100")
    for opt in ("repeat", "random", "single", "consume"):
        P.handle(p, "POST", "cmd", "", {"cmd": opt, "on": True})
    st = P.handle(p, "GET", "state", "", None)[1]
    check(st["repeat"] and st["random"] and st["single"] and st["consume"], "repeat, shuffle, single and consume")
    P.handle(p, "POST", "cmd", "", {"cmd": "random", "on": False})
    check(P.handle(p, "GET", "state", "", None)[1]["random"] is False, "and off again")
    P.handle(p, "POST", "queue", "", {"action": "playnext", "uris": [SONGS[3]["file"]]})
    q = P.handle(p, "GET", "queue", "", None)[1]["queue"]
    check([x["title"] for x in q][:2] == ["Alpha", "Delta"], "play next puts a song right after the current one")
    check(P.handle(p, "GET", "state", "", None)[1]["song"]["title"] == "Alpha", "without interrupting what plays")
    P.handle(p, "POST", "queue", "", {"action": "remove", "ids": [q[1]["id"]]})
    q = P.handle(p, "GET", "queue", "", None)[1]["queue"]
    check("Delta" not in [x["title"] for x in q], "remove from the queue")
    P.handle(p, "POST", "queue", "", {"action": "move", "id": q[2]["id"], "to": 0})
    check(P.handle(p, "GET", "queue", "", None)[1]["queue"][0]["title"] == "Gamma", "move within the queue")
    r = P.handle(p, "POST", "queue", "", {"action": "replace", "uris": [SONGS[4]["file"]]})
    st = P.handle(p, "GET", "state", "", None)[1]
    check(st["song"]["title"] == "Epsilon" and st["length"] == 1 and st["state"] == "play", "replace the queue and play")
    r = P.handle(p, "POST", "queue", "", {"action": "add", "uris": ["NAS/Music/Nope/x.flac"]})
    check(r[0] == 400 and "No such" in r[1]["message"], "a refused add comes back as a readable message")
    r = P.handle(p, "POST", "queue", "", {"action": "add", "dirs": ["NAS/Music/Album B"]})
    check(r[0] == 200 and P.handle(p, "GET", "state", "", None)[1]["length"] == 3, "a whole folder can be added")
    rid = P.handle(p, "GET", "queue", "", None)[1]["queue"][1]["id"]
    rec_ids.add(rid)
    check([x["rec"] for x in P.handle(p, "GET", "queue", "", None)[1]["queue"]] == [False, True, False],
          "songs queued by the recommender are marked")
    P.handle(p, "POST", "queue", "", {"action": "clear"})
    check(P.handle(p, "GET", "state", "", None)[1]["length"] == 0, "clear")

    print("fixed volume")
    mpd.fixed_volume = True
    check(P.handle(p, "GET", "state", "", None)[1]["volume"] is None, "a player with a fixed volume reports none (the page hides the slider)")
    r = P.handle(p, "POST", "cmd", "", {"cmd": "volume", "volume": 10})
    check(r[0] == 400, "and refuses changes")
    mpd.fixed_volume = False

    print("browse and search")
    b = P.handle(p, "GET", "browse", "", None)[1]
    check([d["name"] for d in b["dirs"]] == ["NAS"], "the top level lists the sources")
    b = P.handle(p, "GET", "browse", "path=NAS/Music/Album A", None)[1]
    check([f["title"] for f in b["files"]] == ["Alpha", "Beta", "Gamma"], "a folder lists its songs")
    b = P.handle(p, "GET", "browse", "path=NAS/Music", None)[1]
    check([d["name"] for d in b["dirs"]] == ["Album A", "Album B", "Loose"] and b["files"] == [], "and its folders, sorted")
    s = P.handle(p, "GET", "search", "q=eps", None)[1]
    check([x["title"] for x in s["songs"]] == ["Epsilon"], "search finds songs")
    check(P.handle(p, "GET", "search", "q=a", None)[1]["songs"] == [], "too-short searches are ignored")
    s = P.handle(p, "GET", "search", "q=Bob&by=artist", None)[1]
    check(len(s["songs"]) == 2, "search by artist")
    s = P.handle(p, "GET", "search", "q=psilo", None)[1]
    check([x["title"] for x in s["songs"]] == ["Epsilon"], "search finds text in the middle of a title")
    s = P.handle(p, "GET", "search", "q=Alpha", None)[1]
    check(len(s["songs"]) == 1, "a song matched by its tag and by its file name is listed once")
    untagged = "NAS/Music/Loose/06 - Thaalaattum Poongaatrum Nalalavaa.flac"        # no tags: shown under its file name
    mpd.songs[untagged] = {"file": untagged, "duration": 300.0}
    for q in ("Thaalaattum", "thaalaattum poongaatrum", "Nalalavaa", "06 - Thaal"):
        s = P.handle(p, "GET", "search", "q=" + q.replace(" ", "%20"), None)[1]
        check([x["uri"] for x in s["songs"]] == [untagged], f"a song without a title tag is found by '{q}' in its file name")
    s = P.handle(p, "GET", "search", "q=Thaalaattum&by=title", None)[1]
    check(len(s["songs"]) == 1, "also when searching by title")
    check(P.handle(p, "GET", "search", "q=Thaalaattum&by=artist", None)[1]["songs"] == [], "but not when searching by artist")
    check([x["uri"] for x in P.handle(p, "GET", "search", "q=flac", None)[1]["songs"]] == [], "the file extension does not match")
    check(P.handle(p, "GET", "search", "q=Loose", None)[1]["songs"] == [], "nor does a folder name (that would match every song in it)")
    del mpd.songs[untagged]
    a = P.handle(p, "GET", "library", "kind=artists", None)[1]
    check(a["artists"] == ["Ann", "Bob"], "artists")
    a = P.handle(p, "GET", "library", "kind=albums&artist=Bob", None)[1]
    check(a["albums"] == ["Album B"], "albums of an artist")
    a = P.handle(p, "GET", "library", "kind=tracks&album=Album%20A&artist=Ann", None)[1]
    check([x["title"] for x in a["songs"]] == ["Alpha", "Beta", "Gamma"], "tracks of an album, in track order")

    print("play with an empty queue")
    P.handle(p, "POST", "cmd", "", {"cmd": "stop"})
    P.handle(p, "POST", "queue", "", {"action": "clear"})
    asked = []
    def starter(seen):
        asked.append(seen)
        return 200, {"tracks": [{"rel_path": "Album B/01 Delta.flac", "title": "Delta", "artist": "Bob", "album": "Album B", "score": 0.5}], "how": "taste"}
    p.starter = None
    r = P.handle(p, "POST", "cmd", "", {"cmd": "toggle"})
    check(r[0] == 400 and "queue is empty" in r[1]["message"] and mpd.state == "stop", "no recommender: it says the queue is empty")
    p.starter = starter
    r = P.handle(p, "POST", "cmd", "", {"cmd": "toggle"})
    check(r[0] == 200 and r[1]["started"] == {"title": "Delta", "artist": "Bob", "how": "taste"}, "Play on an empty queue starts the picked song")
    wait_for(lambda: mpd.state == "play" and len(mpd.queue) == 1, "it is queued and playing")
    check(mpd.queue[mpd.pos]["file"].endswith("01 Delta.flac"), "and it is the song the recommender picked")
    check(len(asked) == 1, "the recommender was asked once")
    r = P.handle(p, "POST", "cmd", "", {"cmd": "toggle"})
    check("started" not in r[1] and mpd.state == "pause" and len(asked) == 1, "Play/Pause on a queued song works as before")
    r = P.handle(p, "POST", "cmd", "", {"cmd": "toggle"})
    check("started" not in r[1] and mpd.state == "play" and len(asked) == 1, "and so does resuming")
    P.handle(p, "POST", "cmd", "", {"cmd": "stop"})
    r = P.handle(p, "POST", "cmd", "", {"cmd": "play"})
    check("started" not in r[1] and mpd.state == "play" and len(mpd.queue) == 1 and len(asked) == 1, "a stopped queue that has songs just plays")
    P.handle(p, "POST", "cmd", "", {"cmd": "stop"})
    P.handle(p, "POST", "queue", "", {"action": "clear"})
    p.starter = lambda seen: (503, {"error": "no_embeddings", "message": "The queue is empty, and the library has not been analysed yet."})
    r = P.handle(p, "POST", "cmd", "", {"cmd": "play"})
    check(r[0] == 503 and "not been analysed" in r[1]["message"] and mpd.state == "stop", "nothing to pick from: the reason comes back and nothing plays")
    p.starter = lambda seen: (200, {"tracks": [{"rel_path": "Nowhere/x.flac", "title": "x", "artist": "", "album": "", "score": 0}], "how": "random"})
    p.pathmap, keep_map = type("M", (), {"to_uri": lambda s, rel, c: "NAS/Music/" + rel, "to_rel": lambda s, u: None})(), p.pathmap
    r = P.handle(p, "POST", "cmd", "", {"cmd": "play"})
    check(r[0] == 404 and mpd.state == "stop", "a pick the player does not have is reported, not silently ignored")
    p.pathmap = keep_map
    p.starter = None
    P.handle(p, "POST", "queue", "", {"action": "clear"})

    print("a phone streaming through moOde (AirPlay, Spotify ...)")
    import renderers as RR
    class FakeRend:
        known = True
        def __init__(self):
            self.s, self.calls, self.fail = {"active": False}, [], None
        def status(self, fresh=False):
            return dict(self.s)
        def active(self):
            return bool(self.s.get("active"))
        def disconnect(self, kind):
            if self.fail:
                raise self.fail
            self.calls.append(kind)
    fr = FakeRend()
    real_rend, p.renderers = p.renderers, fr
    P.handle(p, "POST", "cmd", "", {"cmd": "stop"})
    P.handle(p, "POST", "queue", "", {"action": "clear"})
    check(p.state()["renderer"] == {"active": False}, "the state says no renderer is streaming")
    r = P.handle(p, "POST", "cmd", "", {"cmd": "volume", "volume": 33})
    check(r[0] == 200 and mpd.volume == 33, "nothing streaming: the volume is changed as usual")
    fr.s = {"active": True, "kind": "airplay", "name": "AirPlay", "can_disconnect": True}
    check(p.state()["renderer"] == fr.s, "the state carries the streaming renderer (name, whether it can be disconnected)")
    r = P.handle(p, "POST", "cmd", "", {"cmd": "volume", "volume": 60})
    check(r[0] == 409 and "AirPlay is streaming" in r[1]["message"] and mpd.volume == 33, "AirPlay streaming: the volume is left alone, with the reason")
    starts = []
    p.starter = lambda seen: (starts.append(seen), (200, {"tracks": [], "how": "random"}))[1]
    r = P.handle(p, "POST", "cmd", "", {"cmd": "toggle"})
    check(r[0] == 409 and "Disconnect it first" in r[1]["message"] and mpd.state == "stop" and not starts and not mpd.queue,
          "Play on an empty queue does not pick a song over the stream")
    p.starter = None
    P.handle(p, "POST", "queue", "", {"action": "add", "uris": [SONGS[0]["file"]]})
    r = P.handle(p, "POST", "cmd", "", {"cmd": "play"})
    check(r[0] == 200 and mpd.state == "play", "with songs queued, Play still plays (that is the person's choice)")
    P.handle(p, "POST", "cmd", "", {"cmd": "stop"})
    P.handle(p, "POST", "queue", "", {"action": "clear"})
    r = P.handle(p, "POST", "renderer", "", {"action": "disconnect"})
    check(r[0] == 200 and fr.calls == ["airplay"], "Disconnect asks moOde to disconnect the renderer that is streaming")
    r = P.handle(p, "POST", "renderer", "", {"action": "reboot"})
    check(r[0] == 400 and len(fr.calls) == 1, "any other action is refused")
    fr.fail = RR.DisconnectError("moOde is busy with another job. Try again in a moment.", 409)
    r = P.handle(p, "POST", "renderer", "", {"action": "disconnect"})
    check(r[0] == 409 and "busy" in r[1]["message"], "a failure of the call comes back as a readable message")
    fr.fail = None
    fr.s = {"active": True, "kind": "squeezelite", "name": "Squeezelite", "can_disconnect": False}
    r = P.handle(p, "POST", "renderer", "", {"action": "disconnect"})
    check(r[0] == 400 and "cannot be disconnected" in r[1]["message"] and len(fr.calls) == 1, "a renderer that cannot be disconnected here is not touched")
    fr.s = {"active": False}
    r = P.handle(p, "POST", "renderer", "", {"action": "disconnect"})
    check(r[0] == 409 and len(fr.calls) == 1, "nothing streaming: nothing to disconnect")
    ev = p.hub.subscribe()
    while not ev.empty():
        ev.get()
    p._rend_seen = None
    p._renderer_tick()
    check(ev.empty(), "the first look only notes the state")
    fr.s = {"active": True, "kind": "spotify", "name": "Spotify Connect", "can_disconnect": True}
    p._renderer_tick()
    got = [ev.get(timeout=2) for _ in range(ev.qsize() or 1)]
    check(got and got[-1][0] == "status" and got[-1][1]["renderer"]["kind"] == "spotify", "a renderer starting is pushed to the page")
    p._renderer_tick()
    check(ev.empty(), "no change, no push")
    fr.s = {"active": False}
    p._renderer_tick()
    got = [ev.get(timeout=2) for _ in range(ev.qsize() or 1)]
    check(got and got[-1][1]["renderer"] == {"active": False}, "and it ending as well")
    p.renderers = real_rend
    check(p.state()["renderer"] == {"active": False}, "without moOde's database the state just says nothing is streaming")

    print("playlists")
    P.handle(p, "POST", "queue", "", {"action": "add", "uris": uris})
    check(P.handle(p, "POST", "playlist", "", {"action": "save", "name": "Mix"})[0] == 200, "save the queue as a playlist")
    wait_for(lambda: any(e[0] == "playlists" for e in list(events.queue)), "the page is told the playlists changed")
    r = P.handle(p, "POST", "playlist", "", {"action": "save", "name": "Mix"})
    check(r[0] == 409 and "already exists" in r[1]["message"], "saving over an existing name asks first")
    check(P.handle(p, "POST", "playlist", "", {"action": "save", "name": "Mix", "replace": True})[0] == 200, "and can replace it")
    check([x["name"] for x in P.handle(p, "GET", "playlists", "", None)[1]["playlists"]] == ["Mix"], "list playlists")
    P.handle(p, "POST", "playlist", "", {"action": "add", "name": "Mix", "uris": [SONGS[3]["file"]]})
    songs = P.handle(p, "GET", "playlists", "name=Mix", None)[1]["songs"]
    check([x["title"] for x in songs] == ["Alpha", "Beta", "Gamma", "Delta"], "add a song to a playlist")
    P.handle(p, "POST", "playlist", "", {"action": "remove", "name": "Mix", "pos": 0})
    check(len(P.handle(p, "GET", "playlists", "name=Mix", None)[1]["songs"]) == 3, "remove a song from it")
    P.handle(p, "POST", "playlist", "", {"action": "rename", "name": "Mix", "to": "Evening"})
    check([x["name"] for x in P.handle(p, "GET", "playlists", "", None)[1]["playlists"]] == ["Evening"], "rename")
    P.handle(p, "POST", "queue", "", {"action": "clear"})
    P.handle(p, "POST", "playlist", "", {"action": "load", "name": "Evening", "mode": "replace", "play": True})
    st = P.handle(p, "GET", "state", "", None)[1]
    check(st["length"] == 3 and st["state"] == "play", "load a playlist into the queue and play it")
    check(P.handle(p, "POST", "playlist", "", {"action": "save", "name": "a/b"})[0] == 400, "names with a slash are refused")
    P.handle(p, "POST", "playlist", "", {"action": "delete", "name": "Evening"})
    check(P.handle(p, "GET", "playlists", "", None)[1]["playlists"] == [], "delete")

    print("cover art")
    n_before = len([c for c in mpd.commands if c[0] == "albumart"])
    r = P.handle(p, "GET", "art", "uri=" + "NAS/Music/Album A/01 Alpha.flac".replace(" ", "%20"), None)
    check(r[0] == 200 and r[2] == "image/png" and r[1] == PNG, "cover art comes through in full (several chunks)")
    P.handle(p, "GET", "art", "uri=" + "NAS/Music/Album A/02 Beta.flac".replace(" ", "%20"), None)
    check(len([c for c in mpd.commands if c[0] == "albumart"]) == n_before + 3, "the same album is fetched once, then served from memory")
    r = P.handle(p, "GET", "art", "uri=NAS/Music/Album%20B/01%20Delta.flac", None)
    check(r[0] == 404, "no picture: not found (the page shows a placeholder)")

    print("slow cover art does not hold up the controls")
    mpd.art_delay = 1.5
    th = threading.Thread(target=P.handle, args=(p, "GET", "art", "uri=NAS/Music/Album%20C/01%20Slow.flac", None))
    th.start()
    time.sleep(0.3)
    t0 = time.time()
    P.handle(p, "POST", "cmd", "", {"cmd": "pause"})
    dt = time.time() - t0
    check(dt < 0.8, f"pause answers in {dt:.2f}s while a cover is still being read")
    th.join()
    mpd.art_delay = 0

    print("more like this (the recommender)")
    P.handle(p, "POST", "queue", "", {"action": "clear"})
    P.handle(p, "POST", "queue", "", {"action": "add", "uris": [SONGS[0]["file"]]})
    P.handle(p, "POST", "cmd", "", {"cmd": "play"})
    r = P.handle(p, "POST", "similar", "", {"uri": SONGS[0]["file"]})
    q = P.handle(p, "GET", "queue", "", None)[1]["queue"]
    check(r[0] == 200 and r[1]["added"] == 2 and [x["title"] for x in q] == ["Alpha", "Delta", "Epsilon"],
          "the recommender's songs go in right after the current one")
    check(suggestions[-1] == (["Album A/01 Alpha.flac"], 8, "player"), "it is asked about the song by its library name")
    r = P.handle(p, "POST", "similar", "", {"uri": "USB/other/x.flac"})
    check(r[0] == 404, "a song outside the library has no recommendations")

    print("over HTTP (the same routes the page uses)")
    import gzip
    import http.client
    import json
    import os
    os.environ.setdefault("MUSICREC_ENV", "/nonexistent")
    import webui
    from http.server import ThreadingHTTPServer
    webui.HOOKS["player"] = p
    web = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
    web.daemon_threads = True
    threading.Thread(target=web.serve_forever, daemon=True).start()
    hc = http.client.HTTPConnection("127.0.0.1", web.server_address[1])
    hc.request("GET", "/", headers={"Accept-Encoding": "gzip"})
    r = hc.getresponse()
    body = r.read()
    etag = r.getheader("ETag")
    check(r.status == 200 and r.getheader("Content-Encoding") == "gzip" and b"<title>Deeper moOde" in gzip.decompress(body),
          "the page is served once, compressed")
    hc.request("GET", "/", headers={"If-None-Match": etag})
    r = hc.getresponse()
    r.read()
    check(r.status == 304, "and a reload costs nothing (304 Not Modified)")
    hc.request("GET", "/api/player/state")
    r = hc.getresponse()
    check(r.status == 200 and json.loads(r.read())["state"] in ("play", "pause", "stop"), "the state over HTTP")
    hc.request("POST", "/api/player/cmd", body=json.dumps({"cmd": "pause"}), headers={"Content-Type": "application/json"})
    r = hc.getresponse()
    r.read()
    check(r.status == 403, "commands need the page's own header (another website cannot send them)")
    hc.request("POST", "/api/player/cmd", body=json.dumps({"cmd": "pause"}),
               headers={"Content-Type": "application/json", "X-Requested-With": "musicrec-ui"})
    r = hc.getresponse()
    check(r.status == 200 and json.loads(r.read())["ok"], "and work with it")
    hc.request("GET", "/api/player/art?uri=" + "NAS/Music/Album A/01 Alpha.flac".replace(" ", "%20"))
    r = hc.getresponse()
    check(r.status == 200 and r.getheader("Content-Type") == "image/png" and "max-age" in (r.getheader("Cache-Control") or "")
          and r.read() == PNG, "cover art is cached by the browser")
    sc = http.client.HTTPConnection("127.0.0.1", web.server_address[1], timeout=8)
    sc.request("GET", "/api/player/stream")
    sr = sc.getresponse()
    check(sr.status == 200 and sr.getheader("Content-Type") == "text/event-stream", "the event stream opens")
    def read_event():
        ev = data = None
        while True:
            line = sr.fp.readline().decode().rstrip("\n")
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:])
            elif line == "" and ev:
                return ev, data
    ev, data = read_event()
    check(ev == "hello" and "state" in data, "it starts with the current state")
    with mpd.cv:
        mpd.volume = 21
        mpd.emit("mixer")
    seen = []
    t_end = time.time() + 5
    while time.time() < t_end:
        ev, data = read_event()
        seen.append(ev)
        if ev == "status" and data["volume"] == 21:
            break
    check(seen and seen[-1] == "status" and data["volume"] == 21, "a change made anywhere is pushed to the page at once")
    sc.close()
    web.shutdown()
    webui.HOOKS["player"] = None
    r = P.handle(None, "GET", "state", "", None)
    check(r[0] == 503, "without MPD_HOST the player routes say so")

    print("up next, more/less like this, auto-recommend")
    class FakeHelper:
        def __init__(self):
            self.auto, self.score_of, self.fb = True, {}, []
        def feedback(self, kind, rel):
            self.fb.append((kind, rel))
        def set_auto(self, on):
            self.auto = on
    h = FakeHelper()
    p.helper = h
    rec_ids.clear()
    P.handle(p, "POST", "queue", "", {"action": "replace", "uris": [s["file"] for s in SONGS[:3]]})
    P.handle(p, "POST", "cmd", "", {"cmd": "play"})
    wait_for(lambda: (p.last_status or {}).get("state") == "play", "playing")
    r = P.handle(p, "GET", "upnext", "", None)
    check(r[0] == 200 and r[1]["available"] and r[1]["current"]["title"] == "Alpha", "upnext names the song playing")
    check(len(r[1]["more"]) >= 1 and all(0 <= m["score"] <= 99 and m["reason"] for m in r[1]["more"]),
          "upnext offers fresh picks with a 0-99 match score and a reason")
    r = P.handle(p, "GET", "auto", "", None)
    check(r[1] == {"available": True, "on": True}, "auto-recommend reports its state")
    r = P.handle(p, "POST", "auto", "", {"on": False})
    check(r[1]["on"] is False and h.auto is False, "auto-recommend can be switched off")
    r = P.handle(p, "POST", "feedback", "", {"kind": "bogus"})
    check(r[0] == 400, "feedback with an unknown kind is refused")
    r = P.handle(p, "POST", "feedback", "", {"kind": "more"})
    check(r[0] == 200 and r[1]["learned"] and h.fb[-1] == ("more", "Album A/01 Alpha.flac"), "'more like this' is passed to the learning")
    r = P.handle(p, "POST", "feedback", "", {"kind": "less"})
    check(r[0] == 200 and h.fb[-1][0] == "less", "'less like this' is passed to the learning")
    p.helper = None
    check(P.handle(p, "GET", "auto", "", None)[1] == {"available": False, "on": False}, "without the recommender, auto-recommend says it is unavailable")

    print("the connection drops")
    srv.shutdown()
    srv.server_close()
    p.c.disconnect()
    p.c = None
    r = P.handle(p, "GET", "state", "", None)
    check(r[0] == 503 and "cannot reach" in r[1]["message"], "an unreachable player is a clear 503, not a hang")
    print(f"\nall {len(passed)} checks passed")


if __name__ == "__main__":
    main()
