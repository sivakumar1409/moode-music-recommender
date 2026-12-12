#!/usr/bin/env python3
"""The record must never get in the way, must survive upgrades, and must be exportable.

  python tests/test_eventlog.py
"""
import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp())
import config  # noqa: E402

config.DATA = TMP
import eventlog  # noqa: E402
import moode_helper  # noqa: E402

passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


def main():
    print("a broken record never breaks the music")
    blocker = TMP / "afile"
    blocker.write_text("x")
    bad = eventlog.EventLog(blocker / "events.sqlite")          # a folder that cannot exist
    check(bad.log("play_start", rel="a") is None and bad.pick("api", "x", 1, [], [], [], []) is None,
          "writing to an unusable location returns quietly instead of raising")
    check(bad.counts()["events"] == 0, "and counting does too")

    print("what is written")
    log = eventlog.EventLog(TMP / "events.sqlite")
    log.log("play_start", session=5, songid=7, rel="a/b.mp3", pos=2, elapsed=0.0, duration=200.0, added_by="other")
    aid = log.algo({"w_cur": 0.6, "taste": {"enabled": True}})
    check(aid == log.algo({"taste": {"enabled": True}, "w_cur": 0.6}), "the same settings always get the same id")
    pid = log.pick("helper", aid, 1, ["x"], [], ["y"], [{"rel": "y", "score": 0.9}])
    c = log.counts()
    check(c["events"] == 1 and c["picks"] == 1 and c["bytes"] > 0, "events and recommendations are counted")
    db = sqlite3.connect(TMP / "events.sqlite")
    check(json.loads(db.execute("SELECT data FROM events").fetchone()[0])["added_by"] == "other", "details are kept as JSON")
    check(db.execute("PRAGMA journal_mode").fetchone()[0] == "wal", "readers never block the writer (WAL)")
    db.close()

    print("upgrading an older play log keeps its rows")
    old = TMP / "plays.sqlite"
    db = sqlite3.connect(old)
    db.execute("""CREATE TABLE plays(id INTEGER PRIMARY KEY, started REAL, rel_path TEXT, added_by TEXT,
        prev_rel_path TEXT, duration REAL, played REAL, outcome TEXT, hour INTEGER, weekday INTEGER)""")
    db.execute("INSERT INTO plays(started, rel_path, outcome) VALUES(1.0, 'old/song.mp3', 'finished')")
    db.commit()
    db.close()
    pl = moode_helper.PlayLog(old)
    cols = {r[1] for r in pl.db.execute("PRAGMA table_info(plays)")}
    check({"pick_id", "queue_pos", "via", "end_reason", "pauses", "pause_seconds", "seeks", "session"} <= cols,
          "new columns are added to an existing play log")
    check(pl.db.execute("SELECT rel_path, outcome FROM plays").fetchall() == [("old/song.mp3", "finished")],
          "and the old rows are untouched")

    print("export")
    out = TMP / "export"
    env = {"MUSICREC_DATA": str(TMP), "PATH": "/usr/bin:/bin"}
    r = subprocess.run([sys.executable, str(ROOT / "export_data.py"), "--out", str(out)], env=env, capture_output=True,
                       text=True, cwd=ROOT)
    check(r.returncode == 0 and "1 events, 1 recommendations, 1 plays" in r.stdout, "export_data.py reports what it wrote")
    rows = list(csv.DictReader(open(out / "events.csv", encoding="utf-8")))
    check(rows[0]["type"] == "play_start" and json.loads(rows[0]["data"])["added_by"] == "other", "events.csv has the events")
    check(len(list(csv.DictReader(open(out / "picks.csv", encoding="utf-8")))) == 1 and (out / "plays.csv").exists()
          and json.loads((out / "algo.json").read_text())[aid]["w_cur"] == 0.6, "picks.csv, plays.csv and algo.json too")

    print(f"\nall {len(passed)} checks passed")


if __name__ == "__main__":
    main()
