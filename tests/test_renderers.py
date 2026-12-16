#!/usr/bin/env python3
"""renderers.py: which moOde renderer is streaming (from moOde's own flags) and the Disconnect call. A small SQLite
file stands in for moOde's settings database, a local web server for moOde's command/renderer.php."""
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import renderers as R  # noqa: E402

passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


TMP = Path(tempfile.mkdtemp(prefix="rend-"))


def make_db(flags, name="moode.db"):
    p = TMP / name
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE cfg_system (id INTEGER PRIMARY KEY, param TEXT, value TEXT)")
    base = {k[0]: "0" for k in R.KINDS}
    base.update(flags)
    con.executemany("INSERT INTO cfg_system (param, value) VALUES (?, ?)", list(base.items()) + [("peppy_scn_blank_active", "1"), ("volknob", "5")])
    con.commit()
    con.close()
    return p


def setflag(p, flag, value):
    con = sqlite3.connect(p)
    con.execute("UPDATE cfg_system SET value=? WHERE param=?", (value, flag))
    con.commit()
    con.close()


class FakeMoode(BaseHTTPRequestHandler):
    calls = []
    answer = '"job submitted"'

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        FakeMoode.calls.append((self.path, urllib.parse.parse_qs(self.rfile.read(n).decode()), self.headers.get("Content-Type")))
        body = FakeMoode.answer.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def main():
    print("which renderer is streaming")
    db = make_db({})
    r = R.Renderers(db=str(db), ttl=0)
    check(r.status() == {"active": False} and r.known is True and not r.active(), "no flag set: nothing is streaming")
    setflag(db, "aplactive", "1")
    check(r.status() == {"active": True, "kind": "airplay", "name": "AirPlay", "can_disconnect": True}, "AirPlay flag: AirPlay, can be disconnected")
    setflag(db, "aplactive", "0")
    for flag, kind, name, can in (("spotactive", "spotify", "Spotify Connect", True), ("qbzactive", "qobuz", "Qobuz Connect", True),
                                  ("btactive", "bluetooth", "Bluetooth", True), ("rbactive", "roonbridge", "RoonBridge", True),
                                  ("slactive", "squeezelite", "Squeezelite", False), ("paactive", "plexamp", "Plexamp", False),
                                  ("inpactive", "input", "Audio input", False), ("rxactive", "multiroom", "Multiroom receiver", False)):
        setflag(db, flag, "1")
        s = r.status()
        check(s["kind"] == kind and s["name"] == name and s["can_disconnect"] is can, f"{name}: named, disconnect {'offered' if can else 'not offered'}")
        setflag(db, flag, "0")
    check(r.status() == {"active": False}, "an unrelated flag (peppy_scn_blank_active) is not a renderer")
    setflag(db, "slactive", "1")
    setflag(db, "aplactive", "1")
    check(r.status()["kind"] == "airplay", "two flags at once: the first in the list wins")
    setflag(db, "slactive", "0")
    setflag(db, "aplactive", " 1 ")
    check(r.status()["active"] is True, "a flag with stray spaces still counts")
    setflag(db, "aplactive", "0")

    print("caching and unreadable databases")
    r2 = R.Renderers(db=str(db), ttl=5)
    r2.status()
    setflag(db, "aplactive", "1")
    check(r2.status()["active"] is False, "a look within the cache time repeats the last answer")
    check(r2.status(fresh=True)["active"] is True, "a fresh look reads again")
    gone = R.Renderers(db=str(TMP / "missing.db"), ttl=0)
    check(gone.status() == {"active": False} and gone.known is False, "no database: nothing streaming, flagged as unknown, no crash")
    (TMP / "junk.db").write_bytes(b"not a database at all" * 50)
    junk = R.Renderers(db=str(TMP / "junk.db"), ttl=0)
    check(junk.status() == {"active": False} and junk.known is False, "a file that is not a database: same")
    empty = TMP / "empty.db"
    sqlite3.connect(empty).close()
    nt = R.Renderers(db=str(empty), ttl=0)
    check(nt.status() == {"active": False} and nt.known is False, "a database without the settings table: same")
    before = db.stat().st_mtime_ns
    r.status()
    check(db.stat().st_mtime_ns == before, "reading leaves moOde's database untouched")

    print("disconnect")
    srv = HTTPServer(("127.0.0.1", 0), FakeMoode)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    d = R.Renderers(db=str(db), base_url=base, ttl=0)
    d.disconnect("airplay")
    path, form, ctype = FakeMoode.calls[-1]
    check(path == "/command/renderer.php?cmd=disconnect_renderer", "it calls moOde's own disconnect_renderer")
    check(form == {"job": ["airplaysvc"]} and ctype == "application/x-www-form-urlencoded", "with the AirPlay service as the job, as a form")
    d.disconnect("spotify")
    check(FakeMoode.calls[-1][1] == {"job": ["spotifysvc"]}, "Spotify Connect: its service")
    d.disconnect("qobuz")
    check(FakeMoode.calls[-1][1] == {"job": ["qobuzsvc"]}, "Qobuz Connect: its service")
    d.disconnect("bluetooth")
    check(FakeMoode.calls[-1][1] == {"job": ["bt_disconnect"]}, "Bluetooth: moOde's bt_disconnect job (never 'btsvc', which would rename the device)")
    d.disconnect("roonbridge")
    check(FakeMoode.calls[-1][1] == {"job": ["rbrestart"]}, "RoonBridge: its restart job")
    n = len(FakeMoode.calls)
    for kind in ("squeezelite", "plexamp", "multiroom", "input", "nonsense", ""):
        try:
            d.disconnect(kind)
            check(False, f"{kind!r} must be refused")
        except R.DisconnectError as e:
            check(e.code == 400, f"{kind or '(nothing)'}: refused here, never sent to moOde (it would switch a service off for good)" if kind in ("squeezelite", "plexamp", "multiroom") else f"{kind or '(nothing)'}: refused")
    check(len(FakeMoode.calls) == n, "and nothing was sent for any of them")
    FakeMoode.answer = '"worker busy"'
    try:
        d.disconnect("airplay")
        check(False, "a busy worker must be reported")
    except R.DisconnectError as e:
        check(e.code == 409 and "busy" in str(e), "moOde's worker is busy: a clear 409, try again")
    FakeMoode.answer = '"Unknown command"'
    try:
        d.disconnect("airplay")
        check(False, "an unexpected answer must be reported")
    except R.DisconnectError as e:
        check(e.code == 502, "an answer that is not 'job submitted' is an error, not a success")
    srv.shutdown()
    try:
        d.disconnect("airplay")
        check(False, "a moOde that does not answer must be reported")
    except R.DisconnectError as e:
        check(e.code == 503, "moOde not answering: a clear 503")
    try:
        R.Renderers(db=str(db), base_url="").disconnect("airplay")
        check(False, "no address must be reported")
    except R.DisconnectError as e:
        check(e.code == 503, "no moOde address: a clear 503")

    print(f"\nall {len(passed)} checks passed")


if __name__ == "__main__":
    main()
