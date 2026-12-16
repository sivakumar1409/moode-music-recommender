#!/usr/bin/env python3
"""renderers.py: which moOde renderer is streaming, from moOde's own flags. A small SQLite file stands in for moOde's
settings database."""
import os
import sqlite3
import sys
import tempfile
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


def main():
    print("which renderer is streaming")
    db = make_db({})
    r = R.Renderers(db=str(db), ttl=0)
    check(r.status() == {"active": False} and r.known is True and not r.active(), "no flag set: nothing is streaming")
    setflag(db, "aplactive", "1")
    check(r.status() == {"active": True, "kind": "airplay", "name": "AirPlay"}, "AirPlay flag: AirPlay")
    setflag(db, "aplactive", "0")
    for flag, kind, name in (("spotactive", "spotify", "Spotify Connect"), ("qbzactive", "qobuz", "Qobuz Connect"),
                             ("btactive", "bluetooth", "Bluetooth"), ("rbactive", "roonbridge", "RoonBridge"),
                             ("slactive", "squeezelite", "Squeezelite"), ("paactive", "plexamp", "Plexamp"),
                             ("inpactive", "input", "Audio input"), ("rxactive", "multiroom", "Multiroom receiver")):
        setflag(db, flag, "1")
        check(r.status() == {"active": True, "kind": kind, "name": name}, f"{name} flag: {name}")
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

    print(f"\nall {len(passed)} checks passed")


if __name__ == "__main__":
    main()
