"""Program logs: detailed files in data/logs/, kept for 7 days (MUSICREC_LOG_DAYS), plus the normal console/journal
output at INFO level.

  data/logs/musicrec.log     the main program (recommender, moOde helper, control page): every message down to
                             DEBUG detail (each moOde event, each recommendation with its top candidates)
  data/update.log            the scan / embedding runs, every line of their output

Files are rotated daily (name.log.YYYY-MM-DD); anything older than the keep time is deleted.
Settings: MUSICREC_LOG_DAYS (7), MUSICREC_LOG_LEVEL (INFO: the console / journal), MUSICREC_LOG_FILE_LEVEL (DEBUG).
"""
import datetime
import glob
import logging
import logging.handlers
import os
import time

import config

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_checked = {}


def keep_days():
    try:
        return max(1, int(float(os.environ.get("MUSICREC_LOG_DAYS", "7"))))
    except ValueError:
        return 7


def _level(var, default):
    return getattr(logging, os.environ.get(var, default).strip().upper(), getattr(logging, default))


def setup(name="musicrec"):
    """Configure logging for one program: console at INFO, a daily-rotated detail file in data/logs/."""
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_musicrec", False):
            root.removeHandler(h)
    root.setLevel(logging.DEBUG)
    console = logging.StreamHandler()
    console.setLevel(_level("MUSICREC_LOG_LEVEL", "INFO"))
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    console._musicrec = True
    root.addHandler(console)
    try:
        folder = config.DATA / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.TimedRotatingFileHandler(folder / f"{name}.log", when="midnight",
                                                       backupCount=keep_days(), encoding="utf-8", delay=True)
        fh.setLevel(_level("MUSICREC_LOG_FILE_LEVEL", "DEBUG"))
        fh.setFormatter(logging.Formatter(FORMAT))
        fh._musicrec = True
        root.addHandler(fh)
        prune(str(folder / f"{name}.log") + ".*")
    except OSError as e:                              # no disk to write to: the console log still works
        logging.getLogger("musicrec").warning("log files are off (%s)", e)
    for noisy in ("urllib3", "PIL", "matplotlib", "numba", "filelock", "asyncio", "mpd"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return root


def prune(pattern, days=None):
    """Delete rotated files matching `pattern` that are older than the keep time."""
    cutoff = time.time() - (days or keep_days()) * 86400
    for f in glob.glob(pattern):
        try:
            if os.stat(f).st_mtime < cutoff:
                os.unlink(f)
        except OSError:
            pass


def rotate_by_day(path, days=None):
    """For a file other programs append to with a plain open(): once a day (the first call after midnight) move it to
    path.YYYY-MM-DD and delete the ones past the keep time. Cheap: checked at most once a minute per process."""
    path = str(path)
    now = time.time()
    if now - _checked.get(path, 0) < 60:
        return
    _checked[path] = now
    try:
        st = os.stat(path)
    except OSError:
        return
    day = datetime.date.fromtimestamp(st.st_mtime)
    if day < datetime.date.today():
        target, n = f"{path}.{day:%Y-%m-%d}", 1
        while os.path.exists(target):
            n += 1
            target = f"{path}.{day:%Y-%m-%d}.{n}"
        try:
            os.rename(path, target)
        except OSError:
            pass
    prune(path + ".*", days)
