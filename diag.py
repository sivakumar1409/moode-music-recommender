"""Diagnostics: a timestamped record of what the program does and how the machine is doing, for finding why a page
gets slow or hangs. Meant to be temporary: switch it off with MUSICREC_DIAG=0 once the program is stable.

One file per day, data/logs/diag-YYYY-MM-DD.log, one JSON object per line, local time, kept MUSICREC_DIAG_DAYS (3) days:

  start     the program started (version, process id)
  req       one web request: method m, path p, query q, status s, bytes b, milliseconds ms, requests running at the
            start n, thread th. Quick, successful polls of the System page are only counted (see "sys"), not written.
            A page that went away before the answer was finished is s="abort" (and no longer prints an error trace).
  mpd       one command to the music player (MPD): connection conn (cmd = play/skip/queue, art = cover pictures,
            helper = the logger), command, ms, thread, err if it failed
  lock      a wait for the player's command lock or cover-picture lock longer than 50 ms (who waited, how long)
  art       one cover picture: how it was found (cache, albumart, readpicture, moode, none), ms in the queue and ms fetching
  index     the player's song list was re-read from MPD (songs, ms)
  reload    the recommender re-read its database
  ev        every listening event (play_start, play_end, queue_add, ...) with the song
  lag       this program was not scheduled for more than 300 ms (a busy or starved machine, or a long wait holding the
            interpreter): ms
  stacks    what every busy thread was doing (the last few lines of each), written when a request has been running more
            than 5 s or the program stalled for 1 s; at most once a minute. This is the "what is blocking" answer.
  sys       every 10 s: cpu %, cpu waiting for disk %, cores, load, tasks running/blocked, memory %, free MB, swap used,
            temperature, throttling flags, the busiest programs, this program's memory / threads / open files, requests
            running now and the oldest one's age, the longest stall (lag), the polls counted since the last line

To send it for analysis: copy data/logs/diag-*.log (for example with scp from the Pi).
"""
import datetime
import glob
import json
import logging
import os
import queue
import sys
import threading
import time
import traceback

log = logging.getLogger("musicrec")

LAG_MS = 300                    # a stall of the program itself worth a line
STACK_AFTER = 5.0               # seconds a request may run before the thread stacks are written
STACK_LAG_MS = 1000
STACK_EVERY = 60.0              # ... and the stacks are written at most this often
LOCK_MS = 50
METRICS_EVERY = 10.0
POLLS = ("/api/system", "/api/selfupdate", "/health", "/api/diag")        # counted, written only when slow or failing
POLL_MS = 100
IDLE_FRAMES = {"wait", "get", "select", "sleep", "_wait", "serve_forever", "poll", "_worker", "accept", "_wait_for_tstate_lock"}


def _stamp(t):
    return datetime.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S.") + f"{int(t % 1 * 1000):03d}"


def enabled_by_env():
    return os.environ.get("MUSICREC_DIAG", "1").strip().lower() not in ("0", "off", "no", "false")


def keep_days():
    try:
        return max(1, int(float(os.environ.get("MUSICREC_DIAG_DAYS", "3"))))
    except ValueError:
        return 3


def max_bytes():
    try:
        return int(float(os.environ.get("MUSICREC_DIAG_MAX_MB", "40")) * 1e6)
    except ValueError:
        return 40_000_000


class Diag:
    def __init__(self):
        self.on = False
        self.folder = None
        self.keep = 3
        self.cap = 40_000_000
        self.q = queue.SimpleQueue()
        self.lock = threading.Lock()
        self.inflight = {}                      # token -> (monotonic start, method, path, long-running?)
        self.seq = 0
        self.polls = self.polls_slow = 0
        self.lag_max = 0.0
        self.stop = threading.Event()
        self.threads = []
        self.sampler = None
        self.proc = "/proc"
        self.last_dump = 0.0
        self.written = 0
        self.current = None                     # (date string, open file)

    # ------------------------------------------------------------------------------------------ writing
    def start(self, sampler=None, folder=None, proc="/proc", metrics_every=METRICS_EVERY, version=None):
        if self.on:
            return self
        import config
        self.folder = folder or (config.DATA / "logs")
        self.keep, self.cap, self.sampler, self.proc = keep_days(), max_bytes(), sampler, proc
        try:
            os.makedirs(self.folder, exist_ok=True)
            self._prune()
        except OSError as e:
            log.warning("diagnostics are off (%s)", e)
            return self
        self.stop.clear()
        self.on = True
        for name, fn in (("diag-writer", self._writer), ("diag-lag", self._lag_loop),
                         ("diag-metrics", lambda: self._metrics_loop(metrics_every))):
            t = threading.Thread(target=fn, name=name, daemon=True)
            t.start()
            self.threads.append(t)
        self.emit("start", pid=os.getpid(), version=version, python=sys.version.split()[0])
        return self

    def shutdown(self):
        self.on = False
        self.stop.set()
        for t in self.threads:
            t.join(timeout=3)
        self.threads = []
        self._drain()
        self._close()

    def emit(self, kind, /, **kw):
        """Write one line. It never raises: a diagnostic must not be able to break what it watches."""
        if not self.on:
            return
        try:
            rec = {"t": _stamp(time.time()), "k": kind}
            for k, v in kw.items():
                if v is not None:
                    rec[k + "_" if k in ("t", "k") else k] = v        # a field called t or k must not replace the time or the kind
            self.q.put(json.dumps(rec, separators=(",", ":"), default=str))
        except Exception:
            return

    def _path(self, day):
        return os.path.join(self.folder, f"diag-{day}.log")

    def _close(self):
        if self.current:
            try:
                self.current[1].close()
            except OSError:
                pass
            self.current = None

    def _drain(self):
        lines = []
        while True:
            try:
                lines.append(self.q.get_nowait())
            except queue.Empty:
                break
        if lines:
            self._write(lines)

    def _write(self, lines):
        day = datetime.date.today().isoformat()
        try:
            if self.current is None or self.current[0] != day:
                self._close()
                self.current = (day, open(self._path(day), "a", encoding="utf-8"))
                self.written = self.current[1].tell()
                self._prune()
            if self.written > self.cap:                 # a runaway log must not fill the card
                return
            data = "\n".join(lines) + "\n"
            self.current[1].write(data)
            self.current[1].flush()
            self.written += len(data)
            if self.written > self.cap:
                self.current[1].write(json.dumps({"t": _stamp(time.time()), "k": "capped"}) + "\n")
                self.current[1].flush()
        except OSError:
            self._close()

    def _writer(self):
        while not self.stop.is_set():
            try:
                first = self.q.get(timeout=1.0)
            except queue.Empty:
                continue
            batch = [first]
            while len(batch) < 500:
                try:
                    batch.append(self.q.get_nowait())
                except queue.Empty:
                    break
            self._write(batch)

    def _prune(self):
        cutoff = (datetime.date.today() - datetime.timedelta(days=self.keep - 1)).isoformat()
        for p in glob.glob(os.path.join(self.folder, "diag-*.log")):
            day = os.path.basename(p)[5:-4]
            if day < cutoff:
                try:
                    os.remove(p)
                except OSError:
                    pass

    # ------------------------------------------------------------------------------------------ requests
    def begin(self, method, path, long=False):
        if not self.on:
            return None
        try:
            base = path.split("?")[0]
            with self.lock:
                self.seq += 1
                tok = self.seq
                n = len(self.inflight)
                self.inflight[tok] = (time.monotonic(), method, base, long)
            return tok, n, time.monotonic()
        except Exception:
            return None

    def finish(self, dg, method, path, status, size):
        if not dg:
            return
        try:
            self._finish(dg, method, path, status, size)
        except Exception:                                  # never let the timing break a request
            pass

    def _finish(self, dg, method, path, status, size):
        tok, n, t0 = dg
        with self.lock:
            self.inflight.pop(tok, None)
        ms = round((time.monotonic() - t0) * 1000)
        base, _, query = path.partition("?")
        if base in POLLS:
            self.polls += 1
            if status == 200 and ms < POLL_MS:
                return
            self.polls_slow += 1
        self.emit("req", m=method, p=base, q=query[:140] or None, s=status, b=size or None, ms=ms, n=n,
                  th=threading.current_thread().name)

    # ------------------------------------------------------------------------------------------ the program itself
    def _oldest(self):
        now = time.monotonic()
        with self.lock:
            ages = [(now - t, m, p) for t, m, p, long in self.inflight.values() if not long]
            n = len(self.inflight)
        return n, (max(ages) if ages else None)

    def dump_stacks(self, why):
        frames, names = sys._current_frames(), {t.ident: t.name for t in threading.enumerate()}
        me, busy, idle = threading.get_ident(), [], 0
        for ident, f in frames.items():
            if ident == me:
                continue
            st = traceback.extract_stack(f)
            if not st or st[-1].name in IDLE_FRAMES:
                idle += 1
                continue
            busy.append({"th": names.get(ident, str(ident)),
                         "at": [f"{os.path.basename(s.filename)}:{s.lineno} {s.name}" for s in st[-6:]]})
        self.emit("stacks", why=why, idle=idle, busy=busy[:30])

    def _lag_loop(self):
        step, last = 0.25, time.monotonic()
        while not self.stop.wait(step):
            now = time.monotonic()
            lag = (now - last - step) * 1000
            last = now
            self.lag_max = max(self.lag_max, lag)
            if lag >= LAG_MS:
                self.emit("lag", ms=round(lag))
            n, oldest = self._oldest()
            why = None
            if lag >= STACK_LAG_MS:
                why = f"the program stalled {round(lag)} ms"
            elif oldest and oldest[0] >= STACK_AFTER:
                why = f"{oldest[1]} {oldest[2]} has been running {oldest[0]:.1f} s"
            if why and now - self.last_dump >= STACK_EVERY:
                self.last_dump = now
                self.dump_stacks(why)

    # ------------------------------------------------------------------------------------------ the machine
    def _read(self, path):
        try:
            with open(path, "r") as f:
                return f.read()
        except (OSError, UnicodeDecodeError):
            return None

    def _stat(self):
        """cpu jiffies (total, iowait) and the tasks running / blocked, from /proc/stat."""
        txt = self._read(f"{self.proc}/stat")
        out = {}
        for line in (txt or "").splitlines():
            p = line.split()
            if not p:
                continue
            if p[0] == "cpu":
                try:
                    v = [int(x) for x in p[1:9]]
                    out["cpu"] = (sum(v), v[4] if len(v) > 4 else 0)
                except ValueError:
                    pass
            elif p[0] in ("procs_running", "procs_blocked") and len(p) > 1 and p[1].isdigit():
                out[p[0]] = int(p[1])
        return out

    def _self(self):
        out = {"threads": threading.active_count()}
        txt = self._read(f"{self.proc}/self/status") or ""
        for line in txt.splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) > 1 and parts[1].isdigit():
                    out["rss_mb"] = round(int(parts[1]) / 1024)
        try:
            out["fds"] = len(os.listdir(f"{self.proc}/self/fd"))
        except OSError:
            pass
        return out

    def metrics(self, prev=None):
        """One "sys" record (a dict) and the new baseline for the next one."""
        cur = self._stat()
        rec = {}
        if prev and "cpu" in cur and "cpu" in prev and cur["cpu"][0] > prev["cpu"][0]:
            dt = cur["cpu"][0] - prev["cpu"][0]
            rec["iowait"] = round(100.0 * (cur["cpu"][1] - prev["cpu"][1]) / dt, 1)
        for k in ("procs_running", "procs_blocked"):
            if k in cur:
                rec[k.replace("procs_", "")] = cur[k]
        snap = {}
        if self.sampler is not None:
            try:
                snap = self.sampler.snapshot(False) or {}
            except Exception:
                snap = {}
        cpu, mem = snap.get("cpu") or {}, snap.get("mem") or {}
        rec.update({"cpu": cpu.get("total"), "cores": cpu.get("cores"), "mhz": cpu.get("mhz"), "load": snap.get("load"),
                    "mem": mem.get("pct"), "used_mb": mem.get("used_mb"), "swap_mb": mem.get("swap_used_mb"),
                    "temp": snap.get("temp_c"), "throttled": snap.get("throttled"),
                    "top": [f"{p.get('name')} {p.get('cpu')}%" for p in (snap.get("procs") or [])[:3]] or None})
        rec.update(self._self())
        n, oldest = self._oldest()
        rec["inflight"] = n
        rec["oldest_s"] = round(oldest[0], 1) if oldest else None
        rec["lag_max_ms"] = round(self.lag_max)
        rec["polls"], rec["polls_slow"] = self.polls, self.polls_slow
        self.lag_max, self.polls, self.polls_slow = 0.0, 0, 0
        return rec, cur

    def _metrics_loop(self, every):
        prev = None
        while not self.stop.wait(every):
            try:
                rec, prev = self.metrics(prev)
                self.emit("sys", **rec)
            except Exception:                              # a diagnostic must never take the program down
                pass


D = Diag()
emit = D.emit


def timed_client(c, conn):
    """Wrap an MPD client so that every command it runs is written with its time (and nothing else changes)."""
    return c if c is None or isinstance(c, Timed) else Timed(c, conn)


class Timed:
    QUIET = ("idle", "noidle")                 # idle waits on purpose

    def __init__(self, c, conn):
        object.__setattr__(self, "_c", c)
        object.__setattr__(self, "_conn", conn)

    def __getattr__(self, name):
        a = getattr(self._c, name)
        if name.startswith("_") or name in self.QUIET or not callable(a):
            return a
        conn = self._conn

        def call(*args, **kw):
            t = time.monotonic()
            err = None
            try:
                return a(*args, **kw)
            except Exception as e:
                err = type(e).__name__
                raise
            finally:
                if D.on:
                    D.emit("mpd", conn=conn, cmd=name, ms=round((time.monotonic() - t) * 1000), err=err,
                           th=threading.current_thread().name)
        return call

    def __setattr__(self, name, value):
        setattr(self._c, name, value)
