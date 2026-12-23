#!/usr/bin/env python3
"""Tests of the room correction helper (room.py) with the real moOde helper beside it, against tests/fake_mpd.py.

  python tests/test_room.py
"""
import argparse
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="room-"))
os.environ.update(MUSICREC_DATA=str(TMP), MUSICREC_ENV="/nonexistent", MUSICREC_MPD_MUSIC_DIR=str(TMP / "music"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_mpd  # noqa: E402
import moode_helper  # noqa: E402
import player as P  # noqa: E402
import room as R  # noqa: E402
import webui  # noqa: E402
from test_player import SONGS, check, passed, wait_for  # noqa: E402

FILES = [s["file"] for s in SONGS]
# FLAC's own fingerprint of the audio: the clips must stay exactly what Calibrate Stereo looks for in a recording
AUDIO_MD5 = {"level": "d6b10d34aabc8396418d2bedd4b2b146", "sweep": "23019dd0f68076d18fc5343bad824907"}


def audio_md5(data):
    i = data.index(b"fLaC") + 8                                  # the first block is STREAMINFO; the MD5 is its last 16 bytes
    return data[i + 18:i + 34].hex()


def main():
    mpd = fake_mpd.FakeMPD(SONGS)
    _, port = fake_mpd.serve(mpd)
    asked = []

    def suggest(context, k, exclude, source="api"):
        asked.append(list(context))
        return 200, {"tracks": [{"rel_path": "Album B/01 Delta.flac", "title": "Delta", "artist": "Bob", "album": "Album B", "score": .9}], "pick_id": None}

    ap = argparse.ArgumentParser()
    moode_helper.add_args(ap)
    helper = moode_helper.Helper(ap.parse_args(["--mpd-host", "127.0.0.1", "--mpd-port", str(port), "--mpd-prefix", "NAS/Music", "--poll", "0.03"]), suggest=suggest)
    threading.Thread(target=helper.run, daemon=True).start()

    class Moode(BaseHTTPRequestHandler):                          # moOde's own command address
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"config":"stereo.yml"}' if "get_cdsp_config" in self.path else b"{}")

        def log_message(self, *a):
            pass
    moode = ThreadingHTTPServer(("127.0.0.1", 0), Moode)
    threading.Thread(target=moode.serve_forever, daemon=True).start()

    pl = P.Player("127.0.0.1", port, moode_web="")
    import server
    import update
    state = server.State("none")
    work = []
    state.reload = state.check_drives = state.refresh_taste = lambda *a: work.append(1)
    server.TASTE_CHECK_SECONDS, state.taste_sig = 0.05, "changed"
    threading.Thread(target=state.watch, daemon=True).start()
    R.LOAD_SECONDS, R.SOCKETS, R.SHM = 0.4, (), TMP / "shm"
    R.SHM.mkdir()
    room = R.Room(pl, helper, state=state, moode_web=f"http://127.0.0.1:{moode.server_address[1]}").start()
    webui.HOOKS["room"] = room
    web = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
    web.daemon_threads = True
    threading.Thread(target=web.serve_forever, daemon=True).start()
    room.port = web.server_address[1]
    base = f"http://127.0.0.1:{room.port}"

    def get(path, **headers):
        try:
            with urllib.request.urlopen(urllib.request.Request(base + path, headers=headers), timeout=5) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers

    def plays():
        db = sqlite3.connect(TMP / "plays.sqlite")
        try:
            return db.execute("SELECT rel_path, outcome, end_reason FROM plays ORDER BY id").fetchall()
        finally:
            db.close()

    def end(state="stop", **kw):                                   # the clip ended by itself
        with mpd.cv:
            mpd.set_state(state, **kw)

    print("the clips")
    for k, v in R.CLIPS.items():
        code, data, h = get(R.PATH + v["file"])
        check(code == 200 and h["Content-Type"] == "audio/flac" and data == (R.FOLDER / v["file"]).read_bytes() and audio_md5(data) == AUDIO_MD5[k], f"the {k} clip is served and unchanged")
    code, part, h = get(R.PATH + R.CLIPS["sweep"]["file"], Range="bytes=10-19")
    check(code == 206 and part == get(R.PATH + R.CLIPS["sweep"]["file"])[1][10:20] and h["Content-Range"].startswith("bytes 10-19/"), "MPD can ask for a part of a clip")
    check(get(R.PATH + R.CLIPS["sweep"]["file"], Range="bytes=99999999-")[0] == 416, "a part beyond the end is refused")
    check(get(R.PATH + "../../config.py")[0] == 404 and get(R.PATH + "%2e%2e/config.py")[0] == 404, "no other file can be fetched")
    check(get("/api/room/play")[0] == 404, "playing needs a POST")

    print("music is playing, then a clip")
    with mpd.cv:
        mpd.opts.update(random=0, repeat=1, consume=1, single=0)
        mpd.xfade = 5
    pl.queue_action({"action": "replace", "uris": FILES[:4]})
    wait_for(lambda: helper.cur and helper.cur["rel"] == "Album A/01 Alpha.flac", "the recommender follows the song")
    pl.command({"cmd": "seek", "seconds": 12})
    wait_for(lambda: helper.cur["elapsed"] == 12, "and its position")
    asks = len(asked)
    st = room.play("level")
    check(st["status"] == "loading" and mpd.state == "pause", "the clip is loaded first, silently")
    wait_for(lambda: room.state()["status"] == "playing" and mpd.state == "play", "then it starts by itself")
    st = room.state()
    with mpd.cv:
        cur, opts, ver = mpd.current(), dict(mpd.opts), (mpd.xfade, mpd.gain)
    check(cur["file"] == base + R.PATH + R.CLIPS["level"]["file"] and mpd.state == "play" and st["source"] == "network", "without a socket or a folder in the library the clip is streamed from this program")
    check(opts == {"repeat": 0, "random": 0, "single": 1, "consume": 0} and ver == (0, "off"), "repeat, consume, crossfade and ReplayGain are off, single is on")
    check(st["status"] == "playing" and st["session"] and st["interrupted"] == "Alpha", "the page is told what was interrupted")
    check(pl.state()["song"]["title"] == R.CLIPS["level"]["title"], "the player shows a readable title")
    wait_for(lambda: plays()[-1][1] == "stopped", "the interrupted song is logged as stopped, not as a skip")
    time.sleep(0.4)
    check(len(plays()) == 1 and not helper.skipped, "the clip itself is not logged and nothing is disliked")
    check(len(asked) == asks and len(pl.queue()) == 5, "nothing is queued behind the clip")

    time.sleep(0.2)
    n = len(work)
    time.sleep(0.4)
    check(n and len(work) == n, "the background work of the recommender stands still")
    check(update.room_correction_open(), "and no scan or embedding may start")
    on = lambda: [o[0] for o in mpd.outputs if o[2]]
    check(on() == ["ALSA Default"], "the HTTP Server output is off, the DAC's is on")
    with mpd.cv:
        mpd.outputs[2][2] = True                                   # moOde switched it on again
    print("one clip after another")
    room.started -= 60
    end()
    wait_for(lambda: room.state()["status"] == "done", "a clip that ran to its end is reported as finished")
    check(room.state()["session"] and helper.hold, "the session stays open for the next clip")
    room.play("sweep")
    check([q["uri"] for q in pl.queue()][:4] == FILES[:4] and len(pl.queue()) == 5, "the next clip takes the first one's place in the queue")
    check(room.state()["interrupted"] == "Alpha", "and the interrupted song is still remembered")
    check(on() == ["ALSA Default"], "the HTTP Server output is switched off again")
    check(room.stop()["status"] == "stopped" and mpd.state == "stop", "Stop stops")
    time.sleep(0.6)
    check(mpd.state == "stop" and room.state()["status"] == "stopped", "also while loading: it does not start afterwards")
    room.play("level")
    time.sleep(0.2)
    room.play("sweep")
    time.sleep(0.3)
    check(room.state()["status"] == "loading", "a newer play gets its full loading time")
    wait_for(lambda: room.state()["status"] == "playing" and mpd.current()["file"].endswith("sweep_48k.flac"), "and is the one that sounds")
    room.stop()
    wait_for(lambda: room.state()["camilla"] == "stereo.yml", "moOde's CamillaDSP configuration is shown")

    print("finish and resume")
    st = room.finish(True)
    with mpd.cv:
        cur, el, opts, ver = mpd.current(), mpd.elapsed, dict(mpd.opts), (mpd.xfade, mpd.gain)
    check(cur["file"] == FILES[0] and el == 12 and mpd.state == "play", "the interrupted song carries on where it was")
    check(opts == {"repeat": 1, "random": 0, "single": 0, "consume": 1} and ver == (5, "auto"), "every setting is back")
    check([q["uri"] for q in pl.queue()][:4] == FILES[:4] and not any(R.PATH in q["uri"] for q in pl.queue()), "the queue is as it was")
    check(not st["session"] and not room.note.exists(), "the session is closed")
    check(on() == ["ALSA Default", "HTTP Server"], "the HTTP Server output is on again, the others are as they were")
    with mpd.cv:
        mpd.outputs[2][2] = False
    room.play("level")
    room.finish(False)
    check(on() == ["ALSA Default"], "an output that was off before stays off")
    with mpd.cv:
        mpd.outputs[0][2], mpd.outputs[2][2] = False, True
    room.play("level")
    check(on() == ["HTTP Server"], "it is left on when it is the only one")
    room.finish(False)
    with mpd.cv:
        mpd.outputs[0][2] = True
    pl.command({"cmd": "playpos", "pos": 0})
    wait_for(lambda: helper.cur and helper.cur["rel"] == "Album A/01 Alpha.flac", "the recommender follows the music again")

    n = len(work)
    wait_for(lambda: len(work) > n, "the background work goes on afterwards")
    check(not update.room_correction_open(), "and scanning is allowed again")

    print("from this program's folder in the library")
    top = TMP / "music" / R.SUBDIR
    top.mkdir(parents=True)
    room.play("sweep")
    cur = mpd.current()["file"]
    check(cur == f"{R.SUBDIR}/{R.CLIPS['sweep']['file']}" and room.state()["source"] == "library" and room._ours({"file": cur}), "the clip is copied there and played as a file")
    check(audio_md5((TMP / "music" / cur).read_bytes()) == AUDIO_MD5["sweep"], "unchanged")
    (top / "mine.flac").write_bytes(b"x")
    room.finish(True)
    check([p.name for p in top.iterdir()] == ["mine.flac"] and len(pl.queue()) == 4, "afterwards the copy is gone, someone else's file is not")
    (top / "mine.flac").unlink()
    room.play("sweep")
    room.finish(True)
    check(top.is_dir() and not list(top.iterdir()), "the empty folder stays for the next time")
    top.rmdir()

    print("things that go differently")
    room.play("sweep")
    pl.command({"cmd": "playpos", "pos": 1})
    wait_for(lambda: not room.state()["session"], "playing a song during a session ends the session")
    check(mpd.current()["file"] == FILES[1] and mpd.state == "play" and mpd.opts["consume"] == 1 and not helper.hold, "without touching the song, settings back")
    room.play("level")
    again = R.Room(pl, helper)                                     # the program was restarted in the middle
    check(again.saved and again.saved["songid"] is not None and helper.hold, "an open session survives a restart")
    check(on() == ["ALSA Default"], "with the output still off")
    again.finish(False)
    check(on() == ["ALSA Default", "HTTP Server"], "which is put back too")
    check(mpd.state == "stop" and mpd.xfade == 5 and len(pl.queue()) == len([q for q in pl.queue() if R.PATH not in q["uri"]]), "and can still be put back")
    room.saved = None
    room.play("sweep")
    room.last = 0
    with mpd.cv:
        mpd.state = "stop"
    room.last = 0
    wait_for(lambda: room.saved is None, "a forgotten session ends by itself")
    check(mpd.xfade == 5 and not helper.hold, "with the settings back")
    room.play("sweep")
    room.started -= 5
    with mpd.cv:
        mpd.error = "Failed to open audio output"
        mpd.set_state("stop")
    wait_for(lambda: room.state()["status"] == "error", "a player error is noticed")
    check("audio output" in room.state()["message"], "and shown in its own words")
    mpd.error = None
    room.finish()
    with mpd.cv:
        mpd.fail_next = "addid"
    code, out = R.handle(room, "POST", "play", {"clip": "sweep"})
    check(code == 400 and "could not be played" in out["message"] and not room.saved and mpd.xfade == 5 and not helper.hold, "a refused clip leaves everything as it was")
    check(R.handle(room, "POST", "play", {"clip": "../x"})[0] == 400 and R.handle(None, "GET", "state", {})[0] == 503, "bad requests are refused")
    print(f"\n{len(passed)} checks passed")


if __name__ == "__main__":
    main()
