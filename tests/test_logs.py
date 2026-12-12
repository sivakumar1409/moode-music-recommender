#!/usr/bin/env python3
"""Tests of the program logs: detail goes to data/logs, the console stays at INFO, old files go after 7 days.

  python tests/test_logs.py
"""
import io
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="logs-"))
os.environ.update(MUSICREC_DATA=str(TMP), MUSICREC_ENV="/nonexistent")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import config  # noqa: E402
import logsetup  # noqa: E402

passed = []


def check(cond, what):
    if not cond:
        raise AssertionError(what)
    passed.append(what)
    print("  ok  ", what)


def age(path, days):
    t = time.time() - days * 86400
    os.utime(path, (t, t))


root = logsetup.setup("musicrec")
buf = io.StringIO()
console = [h for h in root.handlers if getattr(h, "_musicrec", False) and not hasattr(h, "baseFilename")][0]
console.stream = buf
lg = logging.getLogger("musicrec.test")
lg.debug("a detail line")
lg.info("an info line")
lg.warning("a warning")
for h in root.handlers:
    h.flush()
text = (TMP / "logs" / "musicrec.log").read_text()
check("a detail line" in text and "an info line" in text and "a warning" in text, "the log file has everything, down to DEBUG")
check("a detail line" not in buf.getvalue() and "an info line" in buf.getvalue(), "the console / journal stays at INFO")
check("musicrec.test" in text and text.split()[0].count("-") == 2, "each line has a date, time, level and the part of the program")

fh = [h for h in root.handlers if hasattr(h, "baseFilename")][0]
check(fh.backupCount == 7, "7 daily files are kept")
os.environ["MUSICREC_LOG_DAYS"] = "3"
check(logsetup.keep_days() == 3, "the number of days can be changed")
os.environ["MUSICREC_LOG_DAYS"] = "7"

print("update.log (plain appends, rotated by day)")
u = TMP / "update.log"
u.write_text("old run\n")
age(u, 1.5)
(TMP / "update.log.2020-01-01").write_text("ancient\n")
age(TMP / "update.log.2020-01-01", 40)
(TMP / "update.log.recent").write_text("recent\n")
age(TMP / "update.log.recent", 3)
logsetup._checked.clear()
logsetup.rotate_by_day(u)
rotated = sorted(p.name for p in TMP.glob("update.log.*"))
check(not u.exists() and any(n.startswith("update.log.20") and n != "update.log.2020-01-01" for n in rotated),
      "yesterday's file is renamed with its date")
check("update.log.2020-01-01" not in rotated, "files older than 7 days are deleted")
check("update.log.recent" in rotated, "files younger than 7 days stay")
u.write_text("today\n")
logsetup._checked.clear()
logsetup.rotate_by_day(u)
check(u.read_text() == "today\n", "today's file is left alone")

print("old rotated main logs are pruned at start")
old = TMP / "logs" / "musicrec.log.2020-01-02"
old.write_text("x")
age(old, 30)
logsetup.setup("musicrec")
check(not old.exists(), "rotated files past the keep time are removed when the program starts")
print(f"\nall {len(passed)} checks passed")
