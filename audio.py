"""Decode short windows from a track with ffmpeg (seeks first, so huge WAV/FLAC/DSD files are never read in full)."""
import shutil
import subprocess

import numpy as np

import config


def _ffmpeg():
    """An absolute path, so that subprocess can start ffmpeg with posix_spawn instead of fork(): forking while the AI model's
    OpenMP threads are running (as happens here, one thread decodes the next song while another embeds this one) can
    freeze the child on macOS ("OMP: Warning #191: Forking a process while a parallel region is active")."""
    return shutil.which("ffmpeg") or "ffmpeg"


def load_windows(path, duration, sr, win=None, positions=None):
    win = win or config.WINDOW_SECONDS
    positions = positions or config.WINDOW_POSITIONS
    duration = duration if duration and duration > 0 else 120.0
    n = int(win * sr)
    out = []
    last_err = "no audio returned"
    for pos in positions:
        start = max(0.0, min(duration * pos - win / 2, duration - win))
        cmd = [_ffmpeg(), "-v", "error", "-nostdin", "-ss", f"{start:.2f}", "-t", f"{win}", "-i", str(path),
               "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "pipe:1"]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=30, close_fds=False)   # a healthy window takes well under 2 s
        except subprocess.TimeoutExpired:
            last_err = "ffmpeg timed out (file slow or unreadable)"
            break                                                        # do not wait 30 s for each remaining window
        raw = res.stdout
        if not raw:
            last_err = (res.stderr.decode(errors="replace").strip().splitlines() or ["no audio returned"])[-1]
        a = np.frombuffer(raw, dtype=np.float32)
        if a.size < sr:        # under one second of audio: not usable
            continue
        a = a[:n]
        if a.size < n:
            a = np.pad(a, (0, n - a.size))
        out.append(a.copy())
        if duration <= win * 1.5:   # very short track: one window is enough
            break
    if not out:
        raise RuntimeError(f"could not decode audio: {last_err}")
    return out
