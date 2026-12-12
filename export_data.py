#!/usr/bin/env python3
"""Export everything the recommender has recorded, for analysis in a spreadsheet or a notebook.

  python export_data.py --out ~/music-data

Writes into the folder: events.csv, picks.csv, plays.csv, algo.json. JSON columns (data, context, candidates) stay
JSON text in the CSV files. Nothing is changed or deleted in data/.
"""
import argparse
import csv
import json
import sqlite3
from pathlib import Path

import config


def dump(db_path, table, out):
    if not db_path.exists():
        return 0
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cur = db.execute(f"SELECT * FROM {table}")
    except sqlite3.Error:
        return 0
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([c[0] for c in cur.description])
        n = 0
        for row in cur:
            w.writerow(row)
            n += 1
    db.close()
    return n


def write_algo(events_path, out):
    algo = {}
    if events_path.exists():
        db = sqlite3.connect(f"file:{events_path}?mode=ro", uri=True)
        try:
            algo = {i: json.loads(j) for i, j in db.execute("SELECT id, json FROM algo")}
        except sqlite3.Error:
            pass
        db.close()
    Path(out).write_text(json.dumps(algo, indent=1, ensure_ascii=False))
    return len(algo)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, help="folder to write into (created if missing)")
    args = ap.parse_args()
    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    events = config.DATA / "events.sqlite"
    n_ev = dump(events, "events", out / "events.csv")
    n_pk = dump(events, "picks", out / "picks.csv")
    n_pl = dump(config.DATA / "plays.sqlite", "plays", out / "plays.csv")
    n_algo = write_algo(events, out / "algo.json")
    print(f"wrote {n_ev} events, {n_pk} recommendations, {n_pl} plays and {n_algo} setting sets to {out}")


if __name__ == "__main__":
    main()
