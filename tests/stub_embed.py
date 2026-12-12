#!/usr/bin/env python3
"""Stands in for embed.py in tests: pretends to work for STUB_SECONDS, with a child process like ffmpeg."""
import os
import subprocess
import sys
import time
from pathlib import Path

data = Path(os.environ["MUSICREC_DATA"])
(data / "stub_started").write_text(str(os.getpid()))
child = subprocess.Popen(["sleep", "300"])                      # must die together with us when we are killed
(data / "stub_child_pid").write_text(str(child.pid))
end = time.time() + float(os.environ.get("STUB_SECONDS", "3"))
i = 0
while time.time() < end:
    i += 1
    print(f"  {i}/100  1.00 songs/s  ~1 min left", flush=True)
    time.sleep(0.2)
child.terminate()
(data / "stub_finished").write_text("1")
print("done: stub", flush=True)
sys.exit(0)
