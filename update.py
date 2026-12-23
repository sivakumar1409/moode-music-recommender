#!/usr/bin/env python3
"""One scheduled job: scan the library, and embed only if there is something new, but never while music plays.

Meant to run every 2 hours from a systemd timer (see deploy/). Rules:
  1. If moOde is playing music right now, skip this run entirely. The next scheduled run tries again.
  2. Otherwise scan, and embed anything missing.
  3. While scanning or embedding, a watcher checks the player every 5 seconds. The moment a song starts playing it
     kills the running step on the spot (nothing is lost: every song is saved as soon as it is embedded).
     The work simply continues at the next scheduled run.
Cheap when nothing changed: the scan takes seconds and the AI model is never loaded.

  python update.py                 # scan, then embed anything missing
  python update.py --dry-run       # scan and report what WOULD be embedded
  python update.py --force         # ignore the player: run even while music plays, and never stop early (asks you to confirm:
                                   # the music WILL break up; --yes confirms without asking)
Settings: MUSICREC_LIBRARY, MUSICREC_MODEL (default clap), MUSICREC_DATA, and for the playback check MPD_HOST
(empty = no check, e.g. on the Mac), MPD_PORT, MPD_PASSWORD, MUSICREC_PLAYING_POLL_SECONDS (5).
"""
import argparse
import collections
import datetime
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

import config
import logsetup
import store

HERE = os.path.dirname(os.path.abspath(__file__))
POLL_SECONDS = float(os.environ.get("MUSICREC_PLAYING_POLL_SECONDS", "5"))
SCAN_SCRIPT = os.environ.get("MUSICREC_SCAN_SCRIPT", "scan_library.py")      # overridable for tests
EMBED_SCRIPT = os.environ.get("MUSICREC_EMBED_SCRIPT", "embed.py")


STATE_FILE = config.DATA / "update.state.json"       # what the running update is doing (read by the control page)
REQUEST_FILE = config.DATA / "update.request"        # written by the control page just before it starts a run
PROGRESS = re.compile(r"(\d+)/(\d+)\s+([\d.]+) songs/s\s+~?(.*?)\s*left")


class RunState:
    """data/update.state.json: who started this run, in which phase, how far it is. Exists only while it runs."""

    def __init__(self, trigger, force):
        self.d = {"pid": os.getpid(), "started": time.time(), "trigger": trigger, "force": force, "phase": "starting"}
        self.write()

    def set(self, **kw):
        self.d.update(kw)
        self.write()

    def write(self):
        try:
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.d))
            os.replace(tmp, STATE_FILE)
        except OSError:
            pass

    def clear(self):
        try:
            STATE_FILE.unlink()
        except OSError:
            pass


def who_started_it(force_flag):
    """(trigger, force, acked). The control page leaves a request file; a systemd run is the schedule; else the command line.
    'acked': the person was shown the warning for running while music plays and agreed (the page asks before it asks us)."""
    trigger, force, acked = None, force_flag, False
    try:
        req = json.loads(REQUEST_FILE.read_text())
        REQUEST_FILE.unlink()
        if time.time() - req.get("at", 0) < 120:             # ignore a request left over from long ago
            trigger, force = req.get("trigger", "control page"), force or bool(req.get("force"))
            acked = bool(req.get("ack"))
    except (OSError, ValueError):
        pass
    if trigger is None:
        trigger = "schedule" if os.environ.get("INVOCATION_ID") else "command line"
    return trigger, force, acked


FORCE_WARNING = """
  WARNING: running while music plays WILL very likely break the music.

  - Embedding reads whole audio files (WAV and FLAC are huge) over the network from the NAS. Music from the same NAS and
    network can stutter, drop out or stop for long stretches.
  - It also uses the CPU the player needs, and the Pi can heat up and slow itself down.
  - With this option it does NOT stop when a song starts, and a full run takes hours, so the breaks can last that long.
  - The web pages may feel slow or freeze for moments.

  Better: let the scheduled run do it (it only runs when nothing plays and stops the moment a song starts), or embed on
  a faster computer and copy the result over ("musicrec merge", see deploy/README.md).
"""


def confirm_force(acked, yes_flag):
    """True if the run may go ahead ignoring the player. Never silent: a person must have agreed."""
    if acked or yes_flag:
        return True
    print(FORCE_WARNING, file=sys.stderr)
    if sys.stdin.isatty():
        try:
            return input("  Type 'yes' to run anyway: ").strip().lower() == "yes"
        except EOFError:
            return False
    print("  Not running: add --yes to confirm that you accept this.", file=sys.stderr)
    return False


def log(msg):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    try:
        config.DATA.mkdir(parents=True, exist_ok=True)
        logsetup.rotate_by_day(config.DATA / "update.log")           # one file a day, 7 days kept
        with open(config.DATA / "update.log", "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def room_correction_open():
    """A room correction session (room.py) is open: its note exists. An old note (the program was off) does not count."""
    try:
        return time.time() - (config.DATA / "roomcorrection.json").stat().st_mtime < 3 * 3600
    except OSError:
        return False


class Playback:
    """Asks MPD (moOde's player) whether music is playing. Without MPD_HOST there is nothing to ask."""

    def __init__(self):
        self.host = os.environ.get("MPD_HOST", "").strip()
        self.port = int(os.environ.get("MPD_PORT", "6600"))
        self.password = os.environ.get("MPD_PASSWORD", "")
        self.enabled = bool(self.host)
        self._complained = False

    def is_playing(self):
        """True / False, or None when the player cannot be reached (callers treat that as 'not playing')."""
        if room_correction_open():                               # also between two sweeps, when nothing plays
            return True
        if not self.enabled:
            return False
        try:
            from mpd import MPDClient
            c = MPDClient()
            c.timeout = 5
            c.connect(self.host, self.port)
            try:
                if self.password:
                    c.password(self.password)
                return c.status().get("state") == "play"
            finally:
                try:
                    c.disconnect()
                except Exception:
                    pass
        except ImportError:
            self.enabled = False
            log("python-mpd2 is not installed: the playback check is off")
            return False
        except Exception as e:
            if not self._complained:
                self._complained = True
                log(f"cannot reach the player at {self.host}:{self.port} ({e}); treating it as not playing")
            return None


def run_step(cmd, playback, state=None):
    """Run one step. With `playback`, a watcher thread stops the step (and everything it started) the moment music
    plays. Returns (exit code, stopped_for_music)."""
    log("run: " + " ".join(cmd))
    proc = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            start_new_session=True,
                            env=dict(os.environ, PYTHONUNBUFFERED="1"))     # lines appear in the log as they happen, not in one block at the end               # own process group, so ffmpeg children die too
    stopped, finished = threading.Event(), threading.Event()
    tail, progress = collections.deque(maxlen=12), [0]

    def read_output():
        for line in proc.stdout:
            line = line.rstrip()
            tail.append(line)
            if line.strip():
                log("   " + line.strip())                          # every line, so a problem can be traced afterwards
            if "songs/s" in line:                                 # embed.py prints one of these every 5 songs
                m = PROGRESS.search(line)
                if m and state is not None:
                    state.set(done=int(m.group(1)), total=int(m.group(2)), rate=float(m.group(3)), left=m.group(4))

    def watch():
        while not finished.wait(POLL_SECONDS):
            if playback.is_playing():
                stopped.set()
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                return

    threads = [threading.Thread(target=read_output, daemon=True)]
    if playback is not None and playback.enabled:
        threads.append(threading.Thread(target=watch, daemon=True))
    for t in threads:
        t.start()
    rc = proc.wait()
    finished.set()
    for t in threads:
        t.join(timeout=5)
    return rc, stopped.is_set()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default=os.environ.get("MUSICREC_MODEL", "clap"))
    ap.add_argument("--min-age", type=int, default=600, help="seconds a file must be unchanged before it is read")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="ignore the player: run even while music plays (music WILL break up)")
    ap.add_argument("--yes", action="store_true", help="confirm --force without being asked")
    args = ap.parse_args()

    config.DATA.mkdir(parents=True, exist_ok=True)
    lock = open(config.DATA / "update.lock", "w")            # ONE update at a time: whoever holds this lock is "the" run
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another update is still running; skipping this one")
        return 0
    trigger, force, acked = who_started_it(args.force)
    if force and not args.dry_run and not confirm_force(acked, args.yes):
        log("not started: running while music plays was not confirmed")
        return 2
    state = RunState(trigger, force)
    log(f"update started by: {trigger}" + (" (ignoring the player)" if force else ""))
    try:
        return execute(args, state, force)
    finally:
        state.clear()


def execute(args, state, force):
    try:
        os.nice(19)                                            # children inherit: stay out of the way
    except OSError:
        pass

    playback = None if force else Playback()
    if playback is not None and not args.dry_run and playback.is_playing():
        log("music is playing: skipping this run; the next scheduled run will try again")
        return 0

    py = sys.executable
    state.set(phase="scanning")
    rc, stopped = run_step([py, SCAN_SCRIPT, "--min-age", str(args.min_age)], None if args.dry_run else playback, state)
    if stopped:
        log("music started: scan stopped; the next scheduled run will continue")
        return 0
    if rc != 0:
        log("scan failed; stopping")
        return 1

    n = len(store.pending(store.open_lib(), store.open_emb(), args.model))
    if n == 0:
        log("nothing new to embed")
        return 0
    log(f"{n} songs need embedding with '{args.model}'")
    if args.dry_run:
        return 0
    state.set(phase="embedding", total=n, done=0)
    rc, stopped = run_step([py, EMBED_SCRIPT, "--model", args.model], playback, state)
    if stopped:
        left = len(store.pending(store.open_lib(), store.open_emb(), args.model))
        log(f"music started: embedding stopped at once; {left} songs still waiting; "
            "progress is saved and the next scheduled run will continue")
        return 0
    log("embedding finished" if rc == 0 else f"embedding exited with code {rc}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
