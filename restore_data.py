#!/usr/bin/env python3
"""Put a backup (from backup_data.py or the control page's download) into a data folder, safely.

  python restore_data.py backup.zip                # into this install's data folder
  python restore_data.py backup.zip --into /path   # into another folder
  python restore_data.py --report                  # just say what the data folder holds

It only ADDS what is missing. A database that already exists is never overwritten, merged or deleted: the program
keeps using it and keeps adding to it. (To replace one on purpose, move the existing file away yourself first.)
"""
import argparse
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path

import config

KNOWN = ("events.sqlite", "plays.sqlite", "library.sqlite", "embeddings.sqlite", "taste.json")


def count(db_path, table, where=""):
    try:
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            return db.execute(f"SELECT COUNT(*) FROM {table} {where}").fetchone()[0]
        finally:
            db.close()
    except sqlite3.Error:
        return None


def report(folder):
    """-> list of human-readable lines about what is already in the data folder (empty if nothing)."""
    folder = Path(folder)
    lines = []
    for name, table, label in (("library.sqlite", "tracks", "files in the library index"),
                               ("embeddings.sqlite", "emb", "embedded songs"),
                               ("plays.sqlite", "plays", "plays in the play log"),
                               ("events.sqlite", "events", "listening events recorded")):
        p = folder / name
        if p.exists():
            n = count(p, table)
            lines.append(f"{name}: {'?' if n is None else f'{n:,}'} {label} ({p.stat().st_size / 1e6:.1f} MB)")
    return lines


def restore(zip_path, into):
    into = Path(into)
    into.mkdir(parents=True, exist_ok=True)
    added, kept, bad = [], [], []
    with zipfile.ZipFile(zip_path) as z:
        for name in z.namelist():
            if name not in KNOWN:                     # only our own top-level files: never a path from the zip
                continue
            dest = into / name
            if dest.exists():
                kept.append(name)
                continue
            with tempfile.TemporaryDirectory(dir=into, prefix=".restore-") as tmp:
                part = Path(tmp) / name
                with z.open(name) as src, open(part, "wb") as out:
                    shutil.copyfileobj(src, out)
                if name.endswith(".sqlite"):
                    try:
                        db = sqlite3.connect(part)
                        ok = db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
                        db.close()
                    except sqlite3.Error:
                        ok = False
                    if not ok:
                        bad.append(name)
                        continue
                os.replace(part, dest)                 # same folder: the file appears whole or not at all
            added.append(name)
    return added, kept, bad


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("zip", nargs="?", help="the backup file")
    ap.add_argument("--into", default=str(config.DATA), help="data folder (default: this install's)")
    ap.add_argument("--report", action="store_true", help="only list what the data folder holds")
    a = ap.parse_args()
    if a.report or not a.zip:
        lines = report(a.into)
        print("\n".join(lines) if lines else f"{a.into}: no data yet")
        return 0
    added, kept, bad = restore(a.zip, a.into)
    for n in added:
        print(f"restored  {n}")
    for n in kept:
        print(f"kept      {n}: already in {a.into}; the existing one is used and nothing was overwritten")
    for n in bad:
        print(f"skipped   {n}: damaged in the backup")
    if not (added or kept or bad):
        print("nothing recognised in that file")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
