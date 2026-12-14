"""Live CPU, memory, temperature and "what is using the machine" for this computer (a Raspberry Pi first).

A small thread reads /proc and /sys every couple of seconds (a few tiny file reads, no extra programs) and keeps the last
five minutes, so the page can draw a graph at once. Where a number does not exist (for example no thermal sensor, or not
Linux) the field is simply None and the page says "not available".
"""
import collections
import os
import shutil
import subprocess
import threading
import time

HOUR = 3600                                 # the "highest in the last hour" window
HIST = 150                                  # samples kept: 150 x 2 s = 5 minutes
THROTTLE_NOW = {0: "Under-voltage right now (weak power supply)", 1: "Speed capped right now",
                2: "Throttled right now", 3: "Temperature limit reached right now"}
THROTTLE_SINCE = {16: "Under-voltage happened since boot", 17: "Speed was capped since boot",
                  18: "Was throttled since boot", 19: "Reached the temperature limit since boot"}


def _read(path):
    try:
        with open(path, "r") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def _label(comm, cmdline):
    c = cmdline.replace("\0", " ")
    if "embed.py" in c:
        return "Embedding songs (embed.py)"
    if "scan_library.py" in c:
        return "Scanning the library"
    if "musicrec_app.py" in c:
        return "Recommender and this page"
    if "update.py" in c:
        return "Library update"
    if comm == "mpd":
        return "MPD (the music player)"
    if comm.startswith("php"):
        return "moOde web page (php)"
    return comm


class Sampler:
    def __init__(self, proc="/proc", sys_root="/sys", data_dir=None, interval=2.0, vcgencmd="auto"):
        self.proc, self.sys, self.interval = proc, sys_root, interval
        self.data_dir = data_dir or os.getcwd()
        self.vcgencmd = shutil.which("vcgencmd") if vcgencmd == "auto" else vcgencmd
        self.lock = threading.Lock()
        self.hist = collections.deque(maxlen=HIST)           # (cpu %, memory %, temperature)
        self.latest = {"ok": False, "reason": "no sample yet"}
        self.buckets = collections.deque()                   # [minute, max cpu, max mem, max temp, first t]: one per minute
        self.started = None
        self._prev_cpu = None
        self._prev_proc, self._prev_proc_t = {}, 0.0
        self._procs = []
        self._peak = None                                    # biggest CPU and memory program of the latest look
        self._tick = 0
        self._throttled, self._throttled_t = None, 0.0
        self._stop = threading.Event()
        try:
            self.clk = os.sysconf("SC_CLK_TCK")
            self.page = os.sysconf("SC_PAGE_SIZE")
        except (ValueError, OSError, AttributeError):
            self.clk, self.page = 100, 4096

    # ---------------------------------------------------------------------------------------- the readings
    def _cpu_times(self):
        txt = _read(f"{self.proc}/stat")
        out = {}
        for line in (txt or "").splitlines():
            if not line.startswith("cpu"):
                continue
            p = line.split()
            try:
                v = [int(x) for x in p[1:9]]
            except ValueError:
                continue
            out[p[0]] = (sum(v), v[3] + v[4] if len(v) > 4 else v[3])      # total, idle (+ waiting for disk)
        return out

    def _cpu(self):
        cur = self._cpu_times()
        prev, self._prev_cpu = self._prev_cpu, cur
        if not cur or not prev or "cpu" not in cur:
            return None
        pct = {}
        for k, (t, i) in cur.items():
            pt, pi = prev.get(k, (t, i))
            dt, di = t - pt, i - pi
            pct[k] = 0.0 if dt <= 0 else round(max(0.0, min(100.0, 100.0 * (dt - di) / dt)), 1)
        cores = [pct[k] for k in sorted((k for k in pct if k != "cpu"), key=lambda s: int(s[3:]))]
        mhz = _read(f"{self.sys}/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
        mx = _read(f"{self.sys}/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq")
        return {"total": pct["cpu"], "cores": cores,
                "mhz": int(mhz) // 1000 if mhz and mhz.strip().isdigit() else None,
                "max_mhz": int(mx) // 1000 if mx and mx.strip().isdigit() else None}

    def _mem(self):
        txt = _read(f"{self.proc}/meminfo")
        if not txt:
            return None
        kb = {}
        for line in txt.splitlines():
            k, _, v = line.partition(":")
            parts = v.split()
            if parts and parts[0].isdigit():
                kb[k] = int(parts[0])
        total, avail = kb.get("MemTotal"), kb.get("MemAvailable", kb.get("MemFree"))
        if not total or avail is None:
            return None
        used = total - avail
        return {"total_mb": round(total / 1024), "used_mb": round(used / 1024), "pct": round(100.0 * used / total, 1),
                "swap_total_mb": round(kb.get("SwapTotal", 0) / 1024),
                "swap_used_mb": round((kb.get("SwapTotal", 0) - kb.get("SwapFree", 0)) / 1024)}

    def _vcgencmd(self, *args):
        if not self.vcgencmd:
            return None
        try:
            return subprocess.run([self.vcgencmd, *args], capture_output=True, text=True, timeout=3,
                                  close_fds=False).stdout
        except (OSError, subprocess.SubprocessError):
            return None

    def _temp(self):
        raw = _read(f"{self.sys}/class/thermal/thermal_zone0/temp")
        if raw and raw.strip().lstrip("-").isdigit():
            v = int(raw.strip())
            return round(v / 1000.0 if abs(v) > 200 else float(v), 1)
        out = self._vcgencmd("measure_temp")                  # "temp=48.3'C" on a Pi without the sysfs file
        if out and "=" in out:
            try:
                return float(out.split("=")[1].split("'")[0])
            except ValueError:
                return None
        return None

    def _throttle(self, now):
        if not self.vcgencmd:
            return None
        if now - self._throttled_t >= 10:                      # asking the firmware is a little costly: every 10 s
            self._throttled_t = now
            out = self._vcgencmd("get_throttled")
            val = None
            if out and "=" in out:
                try:
                    val = int(out.strip().split("=")[1], 16)
                except ValueError:
                    val = None
            if val is None:
                self._throttled = None
            else:
                self._throttled = {"hex": hex(val),
                                   "now": [t for b, t in THROTTLE_NOW.items() if val >> b & 1],
                                   "since_boot": [t for b, t in THROTTLE_SINCE.items() if val >> b & 1]}
        return self._throttled

    def _procs_top(self, now):
        """Top programs by CPU, as a share of one core (like `top`). Measured over the time since the last look."""
        cur = {}
        try:
            names = [n for n in os.listdir(self.proc) if n.isdigit()]
        except OSError:
            return []
        for pid in names:
            txt = _read(f"{self.proc}/{pid}/stat")
            if not txt or ")" not in txt:
                continue
            comm = txt[txt.find("(") + 1:txt.rfind(")")]
            f = txt[txt.rfind(")") + 2:].split()
            try:
                ticks, rss = int(f[11]) + int(f[12]), int(f[21])
            except (IndexError, ValueError):
                continue
            cur[pid] = (ticks, rss, comm)
        dt = now - self._prev_proc_t
        out = []
        if self._prev_proc and dt > 0:
            for pid, (ticks, rss, comm) in cur.items():
                pt = self._prev_proc.get(pid)
                if not pt:
                    continue
                cpu = 100.0 * (ticks - pt[0]) / self.clk / dt
                if cpu >= 0.5 or comm in ("mpd",):
                    out.append((cpu, pid, comm, rss))
            out.sort(reverse=True)
            result = []
            for cpu, pid, comm, rss in out[:6]:
                cmd = _read(f"{self.proc}/{pid}/cmdline") or ""
                result.append({"pid": int(pid), "name": _label(comm, cmd), "cpu": round(cpu, 1),
                               "mem_mb": round(rss * self.page / 1048576, 1)})
            self._procs = result
            top = out[0] if out else None
            big = max(cur.items(), key=lambda kv: kv[1][1], default=None)
            def named(pid, comm):
                return _label(comm, _read(f"{self.proc}/{pid}/cmdline") or "")
            self._peak = {"cpu": (named(top[1], top[2]), top[0]) if top else None,
                          "mem": (named(big[0], big[1][2]), big[1][1] * self.page / 1048576) if big else None}
        self._prev_proc, self._prev_proc_t = {p: (v[0], v[1]) for p, v in cur.items()}, now
        return self._procs

    # ---------------------------------------------------------------------------------------- sampling
    def sample(self, now=None):
        now = now or time.time()
        cpu, mem, temp = self._cpu(), self._mem(), self._temp()
        self._tick += 1
        peak = None
        if self._tick % 3 == 1:                               # the program list: every third sample (6 s)
            self._peak = None
            self._procs_top(time.monotonic())
            peak = self._peak
        load = None
        try:
            load = [round(x, 2) for x in os.getloadavg()]
        except (OSError, AttributeError):
            pass
        disk = None
        try:
            u = shutil.disk_usage(self.data_dir)
            disk = {"free_gb": round(u.free / 1e9, 1), "total_gb": round(u.total / 1e9, 1),
                    "pct": round(100.0 * (u.total - u.free) / u.total, 1)}
        except OSError:
            pass
        up = _read(f"{self.proc}/uptime")
        ok = cpu is not None or mem is not None
        snap = {"ok": ok, "t": round(now, 1), "cpu": cpu, "mem": mem, "temp_c": temp, "load": load, "disk": disk,
                "uptime_s": int(float(up.split()[0])) if up else None, "throttled": self._throttle(now),
                "procs": list(self._procs)}
        if not ok:
            snap["reason"] = "this computer does not offer /proc (not Linux)"
        with self.lock:
            self.latest = snap
            if cpu is not None:
                self.hist.append((cpu["total"], mem["pct"] if mem else None, temp))
                self._bucket(now, cpu["total"], mem["pct"] if mem else None, temp, peak)
        return snap

    def _bucket(self, now, cpu, mem, temp, peak=None):
        """Keep the highest reading of every minute, so 'the last hour' costs 60 numbers, not 1800.
        'peak' is the biggest CPU and memory program seen in that look: (name, value) each, or None."""
        if self.started is None:
            self.started = now
        minute = int(now // 60)
        mx = lambda a, b: b if a is None else a if b is None else max(a, b)
        best = lambda a, b: b if a is None else a if b is None else (b if b[1] > a[1] else a)
        pc, pm = (peak or {}).get("cpu"), (peak or {}).get("mem")
        if self.buckets and self.buckets[-1][0] == minute:
            b = self.buckets[-1]
            b[1], b[2], b[3] = mx(b[1], cpu), mx(b[2], mem), mx(b[3], temp)
            b[4], b[5] = best(b[4], pc), best(b[5], pm)
        else:
            self.buckets.append([minute, cpu, mem, temp, pc, pm])
        while self.buckets and self.buckets[0][0] < minute - HOUR // 60 + 1:
            self.buckets.popleft()

    def _max_hour(self):
        if not self.buckets:
            return None
        vals = lambda i: [b[i] for b in self.buckets if b[i] is not None]
        m = lambda i: max(vals(i)) if vals(i) else None
        top = lambda i: max(vals(i), key=lambda x: x[1]) if vals(i) else None
        tc, tm = top(4), top(5)
        return {"cpu": m(1), "mem": m(2), "temp": m(3),
                "top_cpu": {"name": tc[0], "cpu": round(tc[1], 1)} if tc else None,
                "top_mem": {"name": tm[0], "mb": round(tm[1], 1)} if tm else None,
                "span_s": int(min(HOUR, self.buckets[-1][0] * 60 + 60 - self.started))}      # how much of the hour we have seen

    def snapshot(self, history=True):
        with self.lock:
            out = dict(self.latest)
            out["max_1h"] = self._max_hour()
            if history:
                out["hist"] = {"step": self.interval, "cpu": [h[0] for h in self.hist],
                               "mem": [h[1] for h in self.hist], "temp": [h[2] for h in self.hist]}
        return out

    def start(self):
        def loop():
            self.sample()                                      # the first one only sets the baseline for the next
            while not self._stop.wait(self.interval):
                try:
                    self.sample()
                except Exception:                              # a monitor must never take the page down
                    pass
        threading.Thread(target=loop, name="sysmon", daemon=True).start()
        return self

    def stop(self):
        self._stop.set()
