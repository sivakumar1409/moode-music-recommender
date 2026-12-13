"""audio.load_windows: decodes with ffmpeg without fork() (a fork next to running OpenMP threads can hang on macOS)."""
import os, sys, tempfile, wave, struct, subprocess, shutil
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MUSICREC_DATA", tempfile.mkdtemp())
if not shutil.which("ffmpeg"):
    print("no ffmpeg here -> audio test skipped"); sys.exit(0)
import audio
ok = []
def check(c, m):
    print(("  ok   " if c else "  FAIL ") + m); ok.append(c)
    if not c: sys.exit(1)
tmp = Path(tempfile.mkdtemp()); f = tmp / "t.wav"
w = wave.open(str(f), "wb"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
w.writeframes(b"".join(struct.pack("<h", int(3000 * ((i // 40) % 2 * 2 - 1))) for i in range(16000 * 40))); w.close()
check(Path(audio._ffmpeg()).is_absolute(), "ffmpeg is called by its full path")
import _posixsubprocess
real = _posixsubprocess.fork_exec
def no_fork(*a, **k): raise AssertionError("fork_exec was used: the decoder would fork next to the model's threads")
_posixsubprocess.fork_exec = no_fork
try:
    out = audio.load_windows(f, 40.0, 16000, win=5, positions=[0.3, 0.7])
finally:
    _posixsubprocess.fork_exec = real
check(len(out) == 2 and all(len(x) == 5 * 16000 for x in out), "two windows decoded, without a fork")
try:
    audio.load_windows(tmp / "missing.wav", 40.0, 16000, win=5, positions=[0.5]); check(False, "a missing file is an error")
except RuntimeError:
    check(True, "a missing file is an error")
print(f"\nall {len(ok)} checks passed")
