"""sysmon: CPU %, memory, temperature, throttling and the program list, read from a fake /proc and /sys."""
import os, stat, sys, tempfile, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import sysmon

ok = []
def check(c, m):
    print(("  ok   " if c else "  FAIL ") + m); ok.append(c)
    if not c: sys.exit(1)

tmp = Path(tempfile.mkdtemp()); proc, sy = tmp / "proc", tmp / "sys"
def w(p, text):
    p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text)
def stat_file(user, idle, user1, idle1):
    # user nice system idle iowait irq softirq steal
    return (f"cpu  {user+user1} 0 0 {idle+idle1} 0 0 0 0\ncpu0 {user} 0 0 {idle} 0 0 0 0\ncpu1 {user1} 0 0 {idle1} 0 0 0 0\n"
            "intr 1\n")
w(proc / "stat", stat_file(100, 900, 0, 1000))
w(proc / "meminfo", "MemTotal: 4000000 kB\nMemFree: 500000 kB\nMemAvailable: 1000000 kB\nSwapTotal: 2000000 kB\nSwapFree: 1500000 kB\n")
w(proc / "uptime", "3600.50 7000.00\n")
w(sy / "class/thermal/thermal_zone0/temp", "52300\n")
w(sy / "devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", "1500000\n")
w(sy / "devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq", "1800000\n")
def proc_dir(pid, comm, cmdline, ticks, rss_pages):
    # pid (comm) state ppid pgrp session tty tpgid flags minflt cminflt majflt cmajflt utime stime ... rss at field 24
    fields = ["S", "1", "1", "1", "0", "0", "0", "0", "0", "0", "0", str(ticks), "0"] + ["0"] * 8 + [str(rss_pages)]
    w(proc / str(pid) / "stat", f"{pid} ({comm}) " + " ".join(fields) + "\n")
    w(proc / str(pid) / "cmdline", cmdline)
proc_dir(10, "python3", "python\0embed.py\0--model\0clap\0", 100, 25600)
proc_dir(11, "mpd", "/usr/bin/mpd\0", 10, 5000)
proc_dir(12, "busy (x) y", "x\0", 0, 100)                       # a program name with spaces and brackets

fake = tmp / "vcgencmd"
fake.write_text("#!/bin/sh\nif [ \"$1\" = get_throttled ]; then echo throttled=0x50005; else echo \"temp=61.0'C\"; fi\n")
fake.chmod(fake.stat().st_mode | stat.S_IEXEC)

s = sysmon.Sampler(proc=str(proc), sys_root=str(sy), data_dir=str(tmp), interval=0.1, vcgencmd=str(fake))
first = s.sample()
check(first["cpu"] is None, "the first look only sets the baseline (no CPU figure yet)")
time.sleep(0.2)
w(proc / "stat", stat_file(100 + 50, 900 + 50, 0, 1000 + 100))                   # core0 50% busy, core1 idle
proc_dir(10, "python3", "python\0embed.py\0--model\0clap\0", 100 + 150, 25600)  # 150 ticks in ~0.2 s: busy
snap = s.sample()
check(abs(snap["cpu"]["cores"][0] - 50.0) < 0.5 and snap["cpu"]["cores"][1] == 0.0, f"per-core CPU: {snap['cpu']['cores']}")
check(abs(snap["cpu"]["total"] - 25.0) < 0.5, f"total CPU is the average of the cores: {snap['cpu']['total']}")
check(snap["cpu"]["mhz"] == 1500 and snap["cpu"]["max_mhz"] == 1800, "CPU speed now and at most")
check(snap["mem"]["total_mb"] == 3906 and snap["mem"]["pct"] == 75.0, f"memory used counts what is really in use: {snap['mem']}")
check(snap["mem"]["swap_used_mb"] == 488, "swap in use")
check(snap["temp_c"] == 52.3, "temperature from the thermal sensor")
check(snap["uptime_s"] == 3600, "uptime")
check("Under-voltage right now (weak power supply)" in snap["throttled"]["now"] and "Throttled right now" in snap["throttled"]["now"],
      "throttling flags that are active now are spelled out")
check("Under-voltage happened since boot" in snap["throttled"]["since_boot"], "and those that happened earlier")
check(snap["disk"]["total_gb"] > 0, "disk space")
for _ in range(3):
    time.sleep(0.15)
    proc_dir(10, "python3", "python\0embed.py\0--model\0clap\0", 300 + _ * 100, 25600)
    s.sample()
procs = s.snapshot(False)["procs"]
check(procs and procs[0]["name"] == "Embedding songs (embed.py)", f"the busiest program is named in plain words: {procs[:1]}")
check(procs[0]["mem_mb"] == 100.0, "and its memory use is shown")
h = s.snapshot()["hist"]
check(len(h["cpu"]) >= 3 and h["temp"][-1] == 52.3, "the last minutes are kept for the graph")
mx = s.snapshot(False)["max_1h"]
check(mx["cpu"] >= 25.0 and mx["mem"] == 75.0 and mx["temp"] == 52.3, f"the highest CPU, memory and temperature seen are kept: {mx}")
# an old peak drops out after an hour, a recent one stays
h = sysmon.Sampler(proc=str(proc), sys_root=str(sy), data_dir=str(tmp), vcgencmd=None)
base = 1_000_000.0
h._bucket(base, 90.0, 80.0, 70.0)
h._bucket(base + 1800, 40.0, 50.0, 55.0)
m = h._max_hour(); check(m["cpu"] == 90.0 and m["mem"] == 80.0, "a peak from 30 minutes ago still counts")
h._bucket(base + 3700, 10.0, 20.0, None)
m = h._max_hour(); check(m["cpu"] == 40.0 and m["mem"] == 50.0 and m["temp"] == 55.0, f"a peak older than an hour drops out: {m}")
check(len(h.buckets) <= 61, "only about 60 numbers are kept")
tp = s.snapshot(False)["max_1h"]
check(tp["top_cpu"]["name"] == "Embedding songs (embed.py)" and tp["top_cpu"]["cpu"] > 100, f"the busiest program of the hour is named: {tp['top_cpu']}")
check(tp["top_mem"]["name"] == "Embedding songs (embed.py)" and tp["top_mem"]["mb"] == 100.0, f"and the one using most memory: {tp['top_mem']}")
h2 = sysmon.Sampler(proc=str(proc), sys_root=str(sy), data_dir=str(tmp), vcgencmd=None)
h2._bucket(base, 10, 10, None, {"cpu": ("old job", 300.0), "mem": ("old hog", 900.0)})
h2._bucket(base + 600, 10, 10, None, {"cpu": ("recent", 50.0), "mem": ("small", 20.0)})
m2 = h2._max_hour(); check(m2["top_cpu"]["name"] == "old job" and m2["top_mem"]["name"] == "old hog", "the peak within the hour wins, even from 10 minutes ago")
h2._bucket(base + 3700, 10, 10, None, {"cpu": ("recent", 50.0), "mem": ("small", 20.0)})
m2 = h2._max_hour(); check(m2["top_cpu"]["name"] == "recent" and m2["top_mem"]["mb"] == 20.0, "and it drops out after an hour")
# no sensor: falls back to vcgencmd; nothing at all: None, never an error
(sy / "class/thermal/thermal_zone0/temp").unlink()
check(s.sample()["temp_c"] == 61.0, "no sensor file: the Pi firmware tool is used")
bare = sysmon.Sampler(proc=str(tmp / "nope"), sys_root=str(tmp / "nope"), data_dir=str(tmp), vcgencmd=None)
r = bare.sample()
check(r["ok"] is False and r["temp_c"] is None and "reason" in r, "a computer without /proc gives 'not available', not an error")
print(f"\nall {len(ok)} checks passed")
