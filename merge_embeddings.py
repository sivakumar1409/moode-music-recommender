#!/usr/bin/env python3
"""Add the embeddings from another embeddings.sqlite to this machine's one. Nothing already here is changed or removed.

The typical use: embed the NAS on a fast computer, then bring the result to the Pi:

    python merge_embeddings.py ~/nas-embed-data/embeddings.sqlite            # into this machine's data folder
    python merge_embeddings.py FILE.sqlite --into /path/to/other/embeddings.sqlite --model clap

Only rows for songs not yet embedded here (same model) are added. A song is its name (for a drive: "@Nas/album/file.wav"),
so both machines must have scanned the drive under the same name.
"""
import argparse
import sqlite3
import sys
from pathlib import Path

import config
import store


def merge(src, dest, model=None):
    """Returns (added, already_there, other_models_skipped). `src` is opened read-only."""
    sconn = sqlite3.connect(f"file:{Path(src).resolve()}?mode=ro", uri=True, timeout=30)
    try:
        if sconn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise SystemExit(f"{src} is damaged (quick_check failed); nothing was merged")
        want = "WHERE model=?" if model else ""
        args = (model,) if model else ()
        rows = sconn.execute(f"SELECT model, rel_path, dim, vec FROM emb {want}", args).fetchall()
        total = sconn.execute("SELECT COUNT(*) FROM emb").fetchone()[0]
    finally:
        sconn.close()
    dconn = store.open_emb(dest)
    added = there = 0
    try:
        for m, rel, dim, vec in rows:
            if dconn.execute("SELECT 1 FROM emb WHERE model=? AND rel_path=?", (m, rel)).fetchone():
                there += 1
                continue
            dconn.execute("INSERT INTO emb(model, rel_path, dim, vec) VALUES (?,?,?,?)", (m, rel, dim, vec))
            added += 1
            if added % 500 == 0:
                dconn.commit()
        for m, info in sqlite3.connect(f"file:{Path(src).resolve()}?mode=ro", uri=True).execute(
                "SELECT model, info FROM models" if _has(src, "models") else "SELECT 1, 1 WHERE 0"):
            dconn.execute("INSERT OR IGNORE INTO models(model, info) VALUES (?,?)", (m, info))
        dconn.commit()
    finally:
        dconn.close()
    return added, there, total - len(rows)


def _has(path, table):
    c = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True)
    try:
        return bool(c.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone())
    finally:
        c.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", type=Path, help="the embeddings.sqlite to take songs from")
    ap.add_argument("--into", type=Path, default=config.EMB_DB_PATH, help="default: this machine's embeddings.sqlite")
    ap.add_argument("--model", help="only this model (e.g. clap)")
    a = ap.parse_args()
    if not a.source.is_file():
        sys.exit(f"not found: {a.source}")
    if a.source.resolve() == Path(a.into).resolve():
        sys.exit("source and destination are the same file")
    added, there, skipped = merge(a.source, a.into, a.model)
    print(f"added {added} songs to {a.into}; {there} were already there"
          + (f"; {skipped} rows of other models left out" if skipped else ""))


if __name__ == "__main__":
    main()
