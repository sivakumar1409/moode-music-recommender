#!/usr/bin/env python3
"""Tests the server and the moOde helper together against a simulated MPD (no moOde, no AI model needed).

  MUSICREC_DATA=<dir with library.sqlite> python tests/test_queue_logic.py

The test creates random fake embeddings under the model name 'faketest' in a temporary embeddings database.
"""
import os
import shlex
import socketserver
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
TMP = Path(tempfile.mkdtemp())
os.environ["MUSICREC_EMB_DB"] = str(TMP / "emb.sqlite")
os.environ["MUSICREC_DATA"] = os.environ.get("MUSICREC_DATA", str(TMP))

import config  # noqa: E402
import diag  # noqa: E402
import eventlog  # noqa: E402

_test_log = eventlog.EventLog(TMP / "events.sqlite")           # the record of this test, not your real one
eventlog.get = lambda path=None: _test_log
import moode_helper  # noqa: E402
import server  # noqa: E402
import store  # noqa: E402

PREFIX = "NAS/Music"
PORT = 18765


# ---------------------------------------------------------------------------------------------- fake MPD
class FakeMPD:
    def __init__(self, known_uris):
        self.lock = threading.Lock()
        self.known = set(known_uris)
        self.queue = []                    # [{"id": "n", "file": uri}]
        self.next_id = 100
        self.pos, self.state, self.elapsed, self.duration, self.random = 0, "stop", 0.0, 200.0, "0"
        self.version, self.volume, self.repeat = 1, 50, "0"

    def touch(self):
        """Tell clients the queue changed (MPD's playlist version), as it does when anyone edits the queue."""
        with self.lock:
            self.version += 1

    def add(self, uri):
        with self.lock:
            self.version += 1
            self.queue.append({"id": str(self.next_id), "file": uri})
            self.next_id += 1
            return str(self.next_id - 1)

    def play(self, pos, elapsed=0.0):
        with self.lock:
            self.pos, self.state, self.elapsed = pos, "play", elapsed

    def files(self):
        with self.lock:
            return [q["file"] for q in self.queue]

    def reset(self, uris):
        """Stop playback and replace the whole queue."""
        with self.lock:
            self.version += 1
            self.state, self.pos, self.elapsed = "stop", 0, 0.0
            self.queue = []
            for u in uris:
                self.queue.append({"id": str(self.next_id), "file": u})
                self.next_id += 1


def serve_mpd(mpd):
    class H(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"OK MPD 0.23.5\n")
            for raw in self.rfile:
                parts = shlex.split(raw.decode().strip())
                if not parts:
                    continue
                cmd, args = parts[0], parts[1:]
                out = []
                with mpd.lock:
                    if cmd == "status":
                        out = [("volume", mpd.volume), ("random", mpd.random), ("repeat", mpd.repeat),
                               ("playlist", mpd.version), ("playlistlength", len(mpd.queue)), ("state", mpd.state),
                               ("audio", "44100:16:2")]
                        if mpd.state != "stop" and mpd.pos < len(mpd.queue):
                            out += [("song", mpd.pos), ("songid", mpd.queue[mpd.pos]["id"]),
                                    ("elapsed", mpd.elapsed), ("duration", mpd.duration)]
                    elif cmd == "currentsong" and mpd.state != "stop" and mpd.pos < len(mpd.queue):
                        q = mpd.queue[mpd.pos]
                        out = [("file", q["file"]), ("Pos", mpd.pos), ("Id", q["id"]), ("duration", mpd.duration)]
                    elif cmd == "playlistinfo":
                        a, b = (args[0].split(":") + [None])[:2] if args else ("0", None)
                        for i, q in enumerate(mpd.queue):
                            if int(a) <= i < (int(b) if b else len(mpd.queue)):
                                out += [("file", q["file"]), ("Pos", i), ("Id", q["id"])]
                    elif cmd == "addid":
                        if args[0] not in mpd.known:
                            self.wfile.write(b"ACK [50@0] {addid} No such song\n")
                            continue
                        mpd.queue.append({"id": str(mpd.next_id), "file": args[0]})
                        mpd.version += 1
                        mpd.next_id += 1
                        out = [("Id", mpd.next_id - 1)]
                    elif cmd == "deleteid":
                        for k, q in enumerate(mpd.queue):
                            if q["id"] == args[0]:
                                del mpd.queue[k]
                                mpd.version += 1
                                if k < mpd.pos:
                                    mpd.pos -= 1
                                break
                    elif cmd == "lsinfo":
                        d = args[0] if args else ""
                        out = [("file", q) for q in sorted(mpd.known) if os.path.dirname(q) == d]
                    elif cmd == "search":                      # search file "text": substring match on the whole path
                        out = [("file", q) for q in sorted(mpd.known) if args[1].lower() in q.lower()]
                    elif cmd == "password" or cmd == "ping":
                        out = []
                    elif cmd == "close":
                        return
                self.wfile.write("".join(f"{k}: {v}\n" for k, v in out).encode() + b"OK\n")

    class S(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    s = S(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s.server_address[1]


# ---------------------------------------------------------------------------------------------- helpers
def wait_for(cond, what, timeout=6.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for: {what}")


def settle(seconds=0.6):
    time.sleep(seconds)


def upcoming(m):
    return len(m.queue) - m.pos - 1


passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


# ---------------------------------------------------------------------------------------------- the test
def main():
    lib, emb = store.open_lib(), store.open_emb()
    reps = lib.execute("SELECT rel_path FROM tracks WHERE is_rep=1").fetchall()
    assert len(reps) > 1000, "needs the real library index in MUSICREC_DATA"
    rng = np.random.default_rng(0)
    for (rel,) in reps:
        store.save_vec(emb, "faketest", rel, rng.normal(size=32))
    emb.commit()
    all_rels = [r[0] for r in lib.execute("SELECT rel_path FROM tracks").fetchall()]
    start = [r[0] for r in reps[:5]]

    # server
    state = server.State("faketest")
    state.reload(force=True)
    srv = server.ThreadingHTTPServer(("127.0.0.1", PORT), server.make_handler(state))
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    import json
    import urllib.error
    import urllib.request

    def post(path, body):
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    print("server")
    code, out = post("/next", {"context": start[:2], "k": 3})
    check(code == 200 and len(out["tracks"]) == 3, "returns 3 suggestions")
    check(not {t["rel_path"] for t in out["tracks"]} & set(start[:2]), "never suggests the songs just played")
    state.rec.explore = 0                            # deterministic picks for the rest of the test
    code, top = post("/next", {"context": start[:2], "k": 1})
    code, again = post("/next", {"context": start[:2], "k": 1, "exclude": [top["tracks"][0]["rel_path"]]})
    check(again["tracks"][0]["rel_path"] != top["tracks"][0]["rel_path"], "an excluded song is not suggested")
    nfd = unicodedata.normalize("NFD", start[0])
    code, out3 = post("/next", {"context": [nfd], "k": 1})
    check(code == 200, "accents written differently (NFD vs NFC) still resolve")
    code, _ = post("/next", {"context": ["no/such/song.mp3"], "k": 1})
    check(code == 404, "unknown context -> 404")
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health") as r:
        check(json.load(r)["songs"] > 1000, "/health reports the loaded songs")

    # simulated moOde
    mpd = FakeMPD({f"{PREFIX}/{r}" for r in all_rels})
    port = serve_mpd(mpd)

    class A:
        mpd_host, mpd_port, mpd_password, mpd_prefix = "127.0.0.1", port, "", PREFIX
        server, ahead, poll = f"http://127.0.0.1:{PORT}", 2, 0.05

    config.DATA = TMP                                # keep the play log of this test out of your real data folder
    diag.D.start(folder=Path(TMP) / "diaglogs", metrics_every=100)      # the timing log is on for the whole simulation: it must never get in the way
    helper = moode_helper.Helper(A)
    threading.Thread(target=helper.run, daemon=True).start()

    print("queue rules")
    settle()
    check(mpd.files() == [], "does nothing while the player is stopped")

    mpd.add(f"{PREFIX}/{start[0]}")
    mpd.play(0)
    wait_for(lambda: len(mpd.queue) == 3, "2 songs queued after the first starts")
    settle()
    check(len(mpd.queue) == 3 and upcoming(mpd) == 2, "starts with exactly 2 songs ahead, not more")
    check(all(f.startswith(PREFIX + "/") for f in mpd.files()), "queued paths carry the player's folder prefix")

    mpd.play(1)                                      # second-last song begins
    wait_for(lambda: len(mpd.queue) == 4, "one more queued when the second-last song starts")
    settle()
    check(upcoming(mpd) == 2 and len(mpd.queue) == 4, "back to 2 ahead, not 3")

    mpd.play(2, elapsed=10)                          # SKIP: song 2 starts after only a few seconds of song 1
    check(upcoming(mpd) >= 1, "right after a skip a next song is already queued")
    wait_for(lambda: len(mpd.queue) == 5, "queue topped up again after the skip")
    settle()
    check(upcoming(mpd) == 2, "still exactly 2 ahead after skip")

    before = len(mpd.queue)
    mpd.elapsed = 100
    settle()
    check(len(mpd.queue) == before, "no extra songs while playing mid-song")

    print("queue you built yourself")
    mpd.reset([f"{PREFIX}/{r[0]}" for r in reps[10:16]])
    mpd.play(0)
    settle()
    check(len(mpd.queue) == 6, "nothing added while 5 of your own songs are still queued")
    mpd.play(4)
    wait_for(lambda: len(mpd.queue) == 7, "one added when your queue is down to its last 2 songs")
    check(upcoming(mpd) == 2, "ends with 2 ahead")

    print("things it must leave alone")
    mpd.reset(["http://radio.example/stream"])
    mpd.play(0)
    settle()
    check(mpd.files() == ["http://radio.example/stream"], "radio stream is not touched")
    mpd.reset([f"{PREFIX}/{start[0]}"])
    mpd.random = "1"
    mpd.play(0)
    settle()
    check(len(mpd.queue) == 1, "nothing added in MPD random mode")
    mpd.random = "0"

    print("a suggestion MPD does not have")
    code, top = post("/next", {"context": [start[1]], "k": 1})
    bad = f"{PREFIX}/{top['tracks'][0]['rel_path']}"   # the very song the server will suggest first
    mpd.known.discard(bad)                            # ... is unknown to the player's database
    mpd.reset([f"{PREFIX}/{start[1]}"])
    mpd.play(0)
    wait_for(lambda: len(mpd.queue) == 3, "queue filled even though the first suggestion was refused")
    check(bad not in mpd.files(), "the refused song was replaced by another one")

    print("play log")
    mpd.reset([f"{PREFIX}/{start[2]}", f"{PREFIX}/{start[3]}", f"{PREFIX}/{start[4]}"])
    mpd.play(0, elapsed=150)
    settle()
    mpd.elapsed = 197                                # the song plays to within a few seconds of its end ...
    settle()
    mpd.play(1)                                      # ... and the next one starts by itself
    settle()
    check("finished" in {r[0] for r in helper.playlog.db.execute("SELECT outcome FROM plays")},
          "a song played to its end is logged as finished")
    rows = helper.playlog.db.execute("SELECT outcome, added_by FROM plays").fetchall()
    outcomes = {r[0] for r in rows}
    check("skipped" in outcomes, "a song changed early is logged as skipped")
    check({"recommender", "other"} <= {r[1] for r in rows}, "log tells which songs the recommender queued")

    helper.feedback("more", all_rels[0] if isinstance(all_rels, list) else sorted(all_rels)[0])      # the page's 'More like this': an event with a field called kind
    time.sleep(1.5)
    logged = [json.loads(x) for q in sorted((Path(TMP) / "diaglogs").glob("diag-*.log")) for x in q.read_text().splitlines() if x.strip()]
    check(any(r["k"] == "ev" and r.get("type") == "feedback" and r.get("kind") == "more" for r in logged),
          "'More like this' works with the timing log on, and the event is in the log")
    check(any(r["k"] == "ev" and r.get("type") == "play_start" for r in logged) and any(r["k"] == "mpd" and r["conn"] == "helper" for r in logged),
          "the simulated listening is in the timing log too (events and the helper's MPD commands)")

    print(f"\nall {len(passed)} checks passed")


if __name__ == "__main__":
    main()
