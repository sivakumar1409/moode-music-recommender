#!/usr/bin/env python3
"""Tests update.py's playback guard against the simulated MPD, with stand-ins for the scan and the embedding.

  MUSICREC_DATA=<dir with library.sqlite> python tests/test_update_playback.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
import test_queue_logic as t  # noqa: E402

DATA = Path(tempfile.mkdtemp())
shutil.copy(Path(os.environ["MUSICREC_DATA"]) / "library.sqlite", DATA / "library.sqlite")


def env_for(port, seconds, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MUSICREC_", "MPD_"))}
    env.update(MUSICREC_DATA=str(DATA), MUSICREC_PLAYING_POLL_SECONDS="0.3", STUB_SECONDS=str(seconds),
               MUSICREC_SCAN_SCRIPT=str(HERE / "stub_scan.py"), MUSICREC_EMBED_SCRIPT=str(HERE / "stub_embed.py"))
    if port is not None:
        env.update(MPD_HOST="127.0.0.1", MPD_PORT=str(port))
    env.update(extra)
    return env


def reset_markers():
    for n in ("stub_started", "stub_finished", "stub_child_pid", "update.log"):
        (DATA / n).unlink(missing_ok=True)


def run(env, *args, timeout=40):
    reset_markers()
    return subprocess.run([sys.executable, str(ROOT / "update.py"), *args], env=env, capture_output=True,
                          text=True, timeout=timeout, cwd=ROOT)


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def log_text():
    return (DATA / "update.log").read_text() if (DATA / "update.log").exists() else ""


def main():
    mpd = t.FakeMPD({"NAS/Music/a.mp3"})
    port = t.serve_mpd(mpd)
    mpd.reset(["NAS/Music/a.mp3"])

    print("music already playing")
    mpd.play(0)
    r = run(env_for(port, 1))
    t.check(r.returncode == 0 and not (DATA / "stub_started").exists(), "the run is skipped, nothing is started")
    t.check("music is playing: skipping" in log_text(), "the skip is logged")

    print("nothing playing, runs to the end")
    mpd.reset(["NAS/Music/a.mp3"])
    r = run(env_for(port, 1))
    t.check(r.returncode == 0 and (DATA / "stub_finished").exists(), "embedding runs to completion")
    t.check("embedding finished" in log_text(), "completion is logged")

    print("music starts while embedding")
    reset_markers()
    p = subprocess.Popen([sys.executable, str(ROOT / "update.py")], env=env_for(port, 30), cwd=ROOT,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for _ in range(100):
        if (DATA / "stub_child_pid").exists():
            break
        time.sleep(0.1)
    t.check((DATA / "stub_started").exists(), "embedding was started while the player was idle")
    child = int((DATA / "stub_child_pid").read_text())
    t0 = time.time()
    mpd.play(0)                                              # <-- someone presses play
    rc = p.wait(timeout=20)
    took = time.time() - t0
    t.check(took < 3, f"embedding is stopped within seconds of the music starting ({took:.1f}s)")
    t.check(rc == 0 and not (DATA / "stub_finished").exists(), "it was stopped before finishing, and the job exits cleanly")
    time.sleep(0.3)
    t.check(not alive(child), "the helper process it started (like ffmpeg) is gone too")
    t.check("embedding stopped at once" in log_text(), "the stop is logged")

    print("--force")
    mpd.play(0)
    r = run(env_for(port, 1), "--force")
    t.check(r.returncode == 0 and (DATA / "stub_finished").exists(), "--force runs even while music plays")

    print("player not reachable / not configured")
    r = run(env_for(1, 1))                                   # nothing listens on port 1
    t.check(r.returncode == 0 and (DATA / "stub_finished").exists(), "unreachable player counts as not playing")
    r = run(env_for(None, 1))
    t.check(r.returncode == 0 and (DATA / "stub_finished").exists(), "no player configured: no check, job runs")

    print(f"\nall {len(t.passed)} checks passed")


if __name__ == "__main__":
    main()
