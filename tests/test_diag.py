#!/usr/bin/env python3
"""Tests of the diagnostics record (diag.py) and of the cover-picture queue that it was built to watch.

  python tests/test_diag.py
"""
import http.client
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import diag  # noqa: E402
import player as P  # noqa: E402
import webui  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 5000
passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


def wait_for(cond, what, timeout=6.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return
        time.sleep(0.03)
    raise AssertionError(f"timed out waiting for: {what}")


def lines(folder):
    out = []
    for p in sorted(Path(folder).glob("diag-*.log")):
        out += [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    return out


def flushed(d, folder):
    """Wait until everything emitted so far is on disk."""
    time.sleep(1.4)
    return lines(folder)


def fake_proc(root, blocked=3, running=2, idle=100, iowait=50):
    root = Path(root)
    (root / "self" / "fd").mkdir(parents=True, exist_ok=True)
    (root / "self" / "fd" / "0").write_text("")
    (root / "self" / "status").write_text("Name:\tpython\nVmRSS:\t   204800 kB\n")
    (root / "stat").write_text(f"cpu  100 0 50 {idle} {iowait} 0 0 0\nprocs_running {running}\nprocs_blocked {blocked}\n")


class FakeClient:
    """Just enough of an MPD client for the player's cover pictures; each call can be slowed or failed."""
    def __init__(self, log, delay=0.0, covers=None, fail=None):
        self.log, self.delay, self.covers, self.fail = log, delay, covers or {}, fail
        self.timeout = 5

    def connect(self, host, port):
        if self.fail == "connect":
            raise P.MPDConnectionError("refused")

    def password(self, p):
        pass

    def disconnect(self):
        pass

    def albumart(self, uri):
        self.log.append(("albumart", uri))
        time.sleep(self.delay)
        folder = os.path.dirname(uri)
        if folder in self.covers:
            return {"binary": self.covers[folder]}
        raise P.CommandError("52@0 {albumart} No file exists")

    def readpicture(self, uri):
        self.log.append(("readpicture", uri))
        return None

    def status(self):
        return {"state": "stop"}

    def boom(self):
        raise P.CommandError("5@0 {boom} nope")


def main():
    work = Path(tempfile.mkdtemp(prefix="diag-test-"))

    print("the record")
    folder = work / "logs"
    d = diag.D                                   # the one the web handler, the player and the helper write to
    proc = work / "proc"
    fake_proc(proc)
    d.start(folder=folder, proc=str(proc), metrics_every=0.3, version="9.9.9")
    check(d.on and folder.is_dir(), "starting creates the log folder")
    d.emit("ev", type="play_start", song="A.flac")
    d.emit("ev", type="queue_add", kind="recommender", t="clash", k="clash2", bad=object())      # fields named like the call's own
    loop = []
    loop.append(loop)
    d.emit("unwritable", loop=loop)                                                                # something that cannot be written
    recs = flushed(d, folder)
    names = [r["k"] for r in recs]
    check("start" in names and recs[0]["version"] == "9.9.9", "the first line says the program started, with its version")
    check(all(len(r["t"]) == 23 and r["t"][4] == "-" for r in recs), "every line has a local date and time to the millisecond")
    check(any(r["k"] == "ev" and r["type"] == "play_start" for r in recs), "events are written as they happen")
    ev = [r for r in recs if r["k"] == "ev" and r.get("type") == "queue_add"]
    check(len(ev) == 1 and ev[0]["kind"] == "recommender" and ev[0]["t_"] == "clash" and ev[0]["k_"] == "clash2" and len(ev[0]["t"]) == 23,
          "an event with fields called kind, t or k is written (and never raises)")
    check(not any(r["k"] == "unwritable" for r in recs) and any(r["k"] == "start" for r in recs),
          "...and a line that cannot be written is skipped, the others still are")

    print("the machine")
    sysr = [r for r in recs if r["k"] == "sys"]
    check(len(sysr) >= 1, "a machine reading is written on a timer")
    rec = sysr[-1]
    check(rec["blocked"] == 3 and rec["running"] == 2, "tasks running / blocked are read from /proc/stat")
    check(rec["rss_mb"] == 200 and rec["threads"] >= 3 and rec["fds"] == 1, "the program's own memory, threads and open files")
    (proc / "stat").write_text("cpu  200 0 100 200 150 0 0 0\nprocs_running 1\nprocs_blocked 0\n")     # 400 more ticks, 100 of them waiting for the disk
    r2, base = d.metrics({"cpu": (250, 50)})
    check(r2["iowait"] == 25.0, "the share of time waiting for the disk is worked out between two readings")

    print("requests")
    srv = webui.ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    errors = []
    srv.handle_error = lambda req, addr: errors.append(addr)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    webui.HOOKS["sysmon"] = None
    for path in ("/api/version", "/nothing-here", "/api/system"):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", path)
        r = c.getresponse()
        r.read()
        c.close()
    recs = flushed(d, folder)
    req = [r for r in recs if r["k"] == "req"]
    ver = [r for r in req if r["p"] == "/api/version"]
    check(len(ver) == 1 and ver[0]["s"] == 200 and ver[0]["m"] == "GET" and ver[0]["ms"] >= 0 and ver[0]["b"] > 0,
          "a request is written with method, path, status, bytes and milliseconds")
    check(any(r["p"] == "/nothing-here" and r["s"] == 404 for r in req), "a missing page is written with its 404")
    check(not any(r["p"] == "/api/system" for r in req), "a quick poll of the System page is counted, not written")
    sysr = [r for r in recs if r["k"] == "sys"]
    check(sum(r.get("polls", 0) for r in sysr) >= 1, "... and the count appears in the next machine reading")

    class Gone(webui.Handler):
        def do_GET(self):
            raise BrokenPipeError(32, "Broken pipe")

    srv2 = webui.ThreadingHTTPServer(("127.0.0.1", 0), Gone)
    srv2.daemon_threads = True
    errors2 = []
    srv2.handle_error = lambda req, addr: errors2.append(addr)
    threading.Thread(target=srv2.serve_forever, daemon=True).start()
    c = http.client.HTTPConnection("127.0.0.1", srv2.server_address[1], timeout=5)
    c.request("GET", "/api/player/art?uri=x")
    try:
        c.getresponse().read()
    except (http.client.HTTPException, OSError):
        pass
    c.close()
    recs = flushed(d, folder)
    check(any(r["k"] == "req" and r["s"] == "abort" for r in recs), "a page that went away is written as 'abort'")
    check(errors2 == [], "... and it no longer prints an error trace")
    srv2.shutdown()

    print("player commands")
    calls = []
    t = diag.timed_client(FakeClient(calls), "cmd")
    t.timeout = 12
    check(t._c.timeout == 12 and t.timeout == 12, "settings pass straight through the wrapper")
    t.status()
    try:
        t.boom()
    except P.CommandError:
        pass
    recs = flushed(d, folder)
    m = [r for r in recs if r["k"] == "mpd"]
    check(any(r["cmd"] == "status" and r["conn"] == "cmd" and r["ms"] >= 0 for r in m), "each MPD command is written with its time")
    check(any(r["cmd"] == "boom" and r["err"] == "CommandError" for r in m), "a failing command says how it failed (and still fails)")

    print("what is blocking")
    old = (diag.STACK_AFTER, diag.STACK_EVERY)
    diag.STACK_AFTER, diag.STACK_EVERY = 0.4, 0.2
    gate = threading.Lock()
    gate.acquire()

    def stuck_in_here():
        gate.acquire()

    th = threading.Thread(target=stuck_in_here, name="stuck-thread", daemon=True)
    th.start()
    tok = d.begin("POST", "/api/player/cmd")
    wait_for(lambda: any(r["k"] == "stacks" for r in lines(folder)), "the stacks of the busy threads are written", 8)
    st = [r for r in lines(folder) if r["k"] == "stacks"][0]
    check("POST /api/player/cmd" in st["why"], "... with the request that has been running too long")
    check(any(b["th"] == "stuck-thread" and any("stuck_in_here" in a for a in b["at"]) for b in st["busy"]),
          "... and the line each blocked thread is stuck on")
    d.finish(tok, "POST", "/api/player/cmd", 200, 0)
    gate.release()
    diag.STACK_AFTER, diag.STACK_EVERY = old

    print("cover pictures")
    log = []
    p = P.Player("127.0.0.1", 6600, client_factory=lambda: FakeClient(log, delay=0.05, covers={"Music/A": PNG}), moode_web="")
    got = p.art_for("Music/A/01.flac")
    check(got and got[0] == PNG, "the picture still comes through as before")
    p.art_for("Music/A/02.flac")
    p.art_for("Music/Z/01.flac")
    recs = flushed(d, folder)
    art = [r for r in recs if r["k"] == "art"]
    check(len(art) == 3, "each cover request is written")
    check(art[0]["src"] == "albumart" and art[0]["ms"] >= 50 and art[0]["found"] and art[0]["bytes"] == len(PNG),
          "... with where the picture came from and how long it took")
    check(art[1]["src"] == "cache" and art[2]["src"] == "none" and not art[2]["found"], "... a cached one and a missing one")
    locks = [r for r in recs if r["k"] == "lock"]
    gate3 = threading.Event()

    class Slow(FakeClient):
        def albumart(self, uri):
            gate3.wait(3)
            return FakeClient.albumart(self, uri)
    q = P.Player("127.0.0.1", 6600, client_factory=lambda: Slow([], covers={"Music/B": PNG}), moode_web="")
    a = threading.Thread(target=lambda: q.art_for("Music/B/1.flac"), daemon=True)
    b = threading.Thread(target=lambda: q.art_for("Music/C/1.flac"), daemon=True)
    a.start()
    time.sleep(0.2)
    b.start()
    time.sleep(0.3)
    gate3.set()
    a.join(5)
    b.join(5)
    recs = flushed(d, folder)
    check(any(r["k"] == "lock" and r["lock"] == "art" and r["ms"] >= 100 for r in recs),
          "a wait for the cover-picture connection is written, so a queue of pictures shows up")

    print("housekeeping")
    old_day = folder / "diag-2000-01-01.log"
    old_day.write_text("{}\n")
    d._prune()
    check(not old_day.exists(), "files older than the keep time are removed")
    d.shutdown()
    d2 = diag.Diag()
    d2.emit("req")
    check(d2.q.empty(), "nothing is written when it is not started")

    print()
    print(f"all {len(passed)} checks passed")


if __name__ == "__main__":
    main()
