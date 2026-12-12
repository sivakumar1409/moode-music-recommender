#!/usr/bin/env python3
"""Download / back up everything the recommender has collected, as one zip file.

  python backup_data.py                       # listening data -> musicrec-listening-<date>.zip in the current folder
  python backup_data.py --all --out ~/b.zip   # also the library index and the embeddings

  listening: events.sqlite (every play, skip, queue change, recommendation), plays.sqlite, taste.json, plus the same
             as CSV files (csv/) for spreadsheets and notebooks
  all:       the above + library.sqlite and embeddings.sqlite (the expensive part: embedding takes hours on a Pi)

Each database is copied with SQLite's own backup, so the file is consistent even while the program is running.
Nothing in data/ is changed. Restore with restore_data.py (it never overwrites existing data).
"""
import argparse
import os
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path

import config
import export_data

LISTENING = ("events.sqlite", "plays.sqlite")
README = """musicrec backup ({when})

Databases (SQLite; open with any SQLite tool, or restore with restore_data.py):
{files}
csv/   the listening data as spreadsheets: events.csv, picks.csv, plays.csv, algo.json
       (JSON columns stay JSON text)

Restore into a data folder:  python restore_data.py THIS.zip --into data
It only adds files that are missing; it never overwrites a database that already exists.
"""


def locations():
    """name -> where it lives on this machine"""
    return {"events.sqlite": config.DATA / "events.sqlite", "plays.sqlite": config.DATA / "plays.sqlite",
            "library.sqlite": config.DB_PATH, "embeddings.sqlite": config.EMB_DB_PATH}


def snapshot(src, dst):
    """A consistent copy of a live SQLite database."""
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    try:
        d = sqlite3.connect(dst)
        try:
            s.backup(d)
        finally:
            d.close()
    finally:
        s.close()


def sizes(everything=False):
    """{name: bytes} of what a download would contain (for the control page)."""
    out = {}
    for name, path in locations().items():
        if (everything or name in LISTENING) and Path(path).exists():
            out[name] = Path(path).stat().st_size
    return out


def make_zip(out_path, everything=False):
    """Write the zip; returns the list of names inside."""
    names = []
    with tempfile.TemporaryDirectory(prefix="musicrec-backup-") as tmp:
        tmp = Path(tmp)
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for name, path in locations().items():
                if not (everything or name in LISTENING) or not Path(path).exists():
                    continue
                copy = tmp / name
                snapshot(path, copy)
                z.write(copy, name)
                names.append(name)
                copy.unlink()
            for extra in ("taste.json",):
                if (config.DATA / extra).exists():
                    z.write(config.DATA / extra, extra)
                    names.append(extra)
            csvs = tmp / "csv"
            csvs.mkdir()
            ev, pl = tmp / "ev.sqlite", tmp / "pl.sqlite"
            for src, dst in ((config.DATA / "events.sqlite", ev), (config.DATA / "plays.sqlite", pl)):
                if src.exists():
                    snapshot(src, dst)
            export_data.dump(ev, "events", csvs / "events.csv")
            export_data.dump(ev, "picks", csvs / "picks.csv")
            export_data.dump(pl, "plays", csvs / "plays.csv")
            export_data.write_algo(ev, csvs / "algo.json")
            for f in sorted(csvs.iterdir()):
                if f.stat().st_size:
                    z.write(f, f"csv/{f.name}")
                    names.append(f"csv/{f.name}")
            z.writestr("README.txt", README.format(when=time.strftime("%Y-%m-%d %H:%M"),
                                                   files="\n".join(f"  {n}" for n in names if n.endswith(".sqlite"))))
    return names


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", help="zip file to write (default: musicrec-<what>-<date>.zip here)")
    ap.add_argument("--all", action="store_true", help="include the library index and the embeddings")
    a = ap.parse_args()
    out = Path(a.out).expanduser() if a.out else Path(f"musicrec-{'all' if a.all else 'listening'}-{time.strftime('%Y-%m-%d')}.zip")
    names = make_zip(out, a.all)
    print(f"wrote {out} ({os.path.getsize(out) / 1e6:.1f} MB): {', '.join(names)}")


if __name__ == "__main__":
    main()
