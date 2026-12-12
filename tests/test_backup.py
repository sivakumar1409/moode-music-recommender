#!/usr/bin/env python3
"""Tests of the data download, the restore, and "existing data is kept" (scratch folders only).

  python tests/test_backup.py
"""
import http.client
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="backup-"))
os.environ.update(MUSICREC_DATA=str(TMP / "data"), MUSICREC_ENV="/nonexistent")
for v in ("MUSICREC_DB", "MUSICREC_EMB_DB"):
    os.environ.pop(v, None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import backup_data  # noqa: E402
import config  # noqa: E402
import eventlog  # noqa: E402
import restore_data  # noqa: E402
import store  # noqa: E402
import webui  # noqa: E402

passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


def main():
    D = config.DATA
    D.mkdir(parents=True)
    ev = eventlog.EventLog(D / "events.sqlite")
    ev.log("play_start", session=1, rel="a/b.flac", pos=0)
    ev.log("play_end", session=1, rel="a/b.flac", pos=0, elapsed=12.0)
    ev.pick("api", ev.algo({"v": 1}), 1, ["a/b.flac"], [], ["c/d.flac"], [{"rel": "c/d.flac", "score": 0.9}])
    pl = sqlite3.connect(D / "plays.sqlite")
    pl.execute("CREATE TABLE plays(id INTEGER PRIMARY KEY, started REAL, rel_path TEXT, outcome TEXT)")
    pl.execute("INSERT INTO plays(started, rel_path, outcome) VALUES(1, 'a/b.flac', 'finished')")
    pl.commit(); pl.close()
    lib = store.open_lib()
    lib.execute("INSERT INTO tracks(rel_path, fmt, group_id) VALUES('a/b.flac','flac',1)")
    lib.commit(); lib.close()
    emb = store.open_emb()
    store.save_vec(emb, "clap", "a/b.flac", [0.1] * 8)
    emb.commit(); emb.close()
    (D / "taste.json").write_text('{"enabled": true}')

    print("download")
    z1, z2 = TMP / "listening.zip", TMP / "all.zip"
    n1, n2 = backup_data.make_zip(z1), backup_data.make_zip(z2, everything=True)
    check({"events.sqlite", "plays.sqlite", "taste.json"} <= set(n1) and "library.sqlite" not in n1
          and "embeddings.sqlite" not in n1, "listening data: events, plays, settings (not the big index)")
    check({"library.sqlite", "embeddings.sqlite"} <= set(n2), "everything adds the index and the embeddings")
    check({"csv/events.csv", "csv/plays.csv", "csv/picks.csv", "csv/algo.json"} <= set(n1),
          "with the same data as spreadsheets")
    with zipfile.ZipFile(z2) as z:
        z.extract("events.sqlite", TMP / "x")
        z.extract("plays.sqlite", TMP / "x")
        check("play_start" in z.read("csv/events.csv").decode(), "the spreadsheet holds the events")
    db = sqlite3.connect(TMP / "x" / "events.sqlite")
    check(db.execute("SELECT COUNT(*) FROM events").fetchone()[0] >= 2 and db.execute("SELECT COUNT(*) FROM picks").fetchone()[0] == 1,
          "the downloaded database opens and has the events and recommendations")
    check(sqlite3.connect(TMP / "x" / "plays.sqlite").execute("SELECT COUNT(*) FROM plays").fetchone()[0] == 1, "and the plays")
    check(restore_data.report(D) and any("events" in l for l in restore_data.report(D)), "a report says what the data folder holds")

    print("the control page")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), webui.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    c = http.client.HTTPConnection("127.0.0.1", port)
    c.request("GET", "/api/download?what=listening")
    r = c.getresponse()
    body = r.read()
    check(r.status == 200 and r.getheader("Content-Type") == "application/zip" and
          "attachment" in (r.getheader("Content-Disposition") or "") and int(r.getheader("Content-Length")) == len(body),
          "a download link returns a zip file")
    zf = zipfile.ZipFile(io.BytesIO(body))
    check("events.sqlite" in zf.namelist() and "embeddings.sqlite" not in zf.namelist(), "with the listening data")
    c.request("GET", "/api/download?what=all")
    zf = zipfile.ZipFile(io.BytesIO(c.getresponse().read()))
    check("embeddings.sqlite" in zf.namelist(), "and 'everything' includes the embeddings")
    check(not list((D / ".download").glob("*")), "no temporary files are left behind")
    c.request("GET", "/api/status")
    st = json.loads(c.getresponse().read())
    check(st["download"]["listening"] > 0 and st["download"]["all"] > st["download"]["listening"], "the page shows the sizes")
    # the program keeps writing while a download is made: the copy is still consistent
    t_stop = time.time() + 1.0
    def writer():
        i = 0
        while time.time() < t_stop:
            ev.log("pause", session=1, rel="a/b.flac", pos=0, elapsed=float(i)); i += 1
    th = threading.Thread(target=writer); th.start()
    for _ in range(5):
        backup_data.make_zip(TMP / "live.zip")
        with zipfile.ZipFile(TMP / "live.zip") as z:
            z.extract("events.sqlite", TMP / "live")
        check_db = sqlite3.connect(TMP / "live" / "events.sqlite")
        assert check_db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        check_db.close()
    th.join()
    check(True, "a download made while the program is writing is a consistent copy")
    srv.shutdown()

    print("restore never overwrites")
    fresh = TMP / "fresh"
    added, kept, bad = restore_data.restore(z2, fresh)
    check({"events.sqlite", "plays.sqlite", "library.sqlite", "embeddings.sqlite", "taste.json"} <= set(added) and not kept,
          "into an empty folder: everything is restored")
    check(sqlite3.connect(fresh / "plays.sqlite").execute("SELECT COUNT(*) FROM plays").fetchone()[0] == 1, "and usable")
    # the existing data grows, then a restore of the OLD backup must leave it alone
    pl = sqlite3.connect(fresh / "plays.sqlite")
    pl.execute("INSERT INTO plays(started, rel_path, outcome) VALUES(2, 'x/y.flac', 'skipped')")
    pl.commit(); pl.close()
    (fresh / "taste.json").write_text('{"enabled": false}')
    added, kept, bad = restore_data.restore(z2, fresh)
    check(not added and set(kept) >= {"plays.sqlite", "events.sqlite", "embeddings.sqlite"},
          "into a folder that has data: nothing is replaced")
    check(sqlite3.connect(fresh / "plays.sqlite").execute("SELECT COUNT(*) FROM plays").fetchone()[0] == 2
          and (fresh / "taste.json").read_text() == '{"enabled": false}', "existing plays and settings are as they were")
    (fresh / "embeddings.sqlite").unlink()
    added, kept, bad = restore_data.restore(z2, fresh)
    check(added == ["embeddings.sqlite"], "a missing file is filled in, the rest is untouched")
    evil = TMP / "evil.zip"
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("../escape.sqlite", "x")
        z.writestr("events.sqlite", "this is not a database")
    added, kept, bad = restore_data.restore(evil, TMP / "e2")
    check(not (TMP / "escape.sqlite").exists() and bad == ["events.sqlite"] and not (TMP / "e2" / "events.sqlite").exists(),
          "a path trick or a damaged database in a zip is ignored")

    print("opening the programs on existing data keeps it")
    before = {n: (D / n).stat().st_size for n in ("plays.sqlite", "events.sqlite", "embeddings.sqlite")}
    ev2 = eventlog.EventLog(D / "events.sqlite")
    ev2.log("helper_start", session=None)
    st2 = store.open_lib(); st2.close(); store.open_emb().close()
    import moode_helper
    moode_helper.PlayLog(D / "plays.sqlite")
    check(sqlite3.connect(D / "plays.sqlite").execute("SELECT COUNT(*) FROM plays").fetchone()[0] == 1 and
          sqlite3.connect(D / "events.sqlite").execute("SELECT COUNT(*) FROM events").fetchone()[0] > 2 and
          sqlite3.connect(D / "embeddings.sqlite").execute("SELECT COUNT(*) FROM emb").fetchone()[0] == 1,
          "starting again adds to the existing databases and loses nothing")
    print(f"\nall {len(passed)} checks passed")
    import shutil
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    main()
