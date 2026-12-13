"""Shared settings. Everything path-like can be overridden with environment variables,
so the same code runs on the laptop and on the Raspberry Pi."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _load_env_file():
    """Read musicrec.env (written by the Pi installer) so manual runs behave exactly like the services.
    Real environment variables always win. On the Mac there is no such file and nothing changes."""
    f = Path(os.environ.get("MUSICREC_ENV", ROOT / "musicrec.env"))
    if not f.is_file():
        return
    for line in f.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


_load_env_file()
DATA = Path(os.environ.get("MUSICREC_DATA", ROOT / "data"))
DB_PATH = Path(os.environ.get("MUSICREC_DB", DATA / "library.sqlite"))
EMB_DB_PATH = Path(os.environ.get("MUSICREC_EMB_DB", DATA / "embeddings.sqlite"))

# Where the audio files live on THIS machine (the Pi will use its own mount point).
# MUSICREC_LIBRARY unset: the laptop default. Set but empty: no main library (only drives found automatically).
_lib = os.environ.get("MUSICREC_LIBRARY")
DEFAULT_LIBRARY = Path("/Users/sivakumars/MyFiles/HT/audio backup") if _lib is None else (Path(_lib) if _lib.strip() else None)

AUDIO_EXTS = {".mp3", ".flac", ".wav", ".m4a", ".wma", ".dff", ".dsf", ".ogg", ".opus", ".aac", ".aiff", ".aif"}

# Which copy of a song we embed (cheapest to read first) and which we would actually play (best quality first).
EMBED_RANK = {"mp3": 0, "m4a": 1, "aac": 2, "flac": 3, "wav": 4, "wma": 5, "ogg": 6, "opus": 7, "aiff": 8, "aif": 8, "dsf": 9, "dff": 10}
PLAY_RANK = {"dsf": 0, "dff": 1, "flac": 2, "wav": 3, "aiff": 4, "aif": 4, "m4a": 5, "ogg": 6, "opus": 6, "aac": 7, "mp3": 8, "wma": 9}

# Same duration within this many seconds + same normalised title = same song.
DUP_DURATION_TOLERANCE = 2.5

# Embedding models we can benchmark. "sr" is the sample rate the model expects.
MODELS = {
    "mert95": {"hf": "m-a-p/MERT-v1-95M", "kind": "mert", "sr": 24000},
    "mert330": {"hf": "m-a-p/MERT-v1-330M", "kind": "mert", "sr": 24000},
    "clap": {"hf": "laion/clap-htsat-unfused", "kind": "clap", "sr": 48000},
}

# Each track is represented by a few short windows, averaged.
WINDOW_SECONDS = 10.0
WINDOW_POSITIONS = (0.2, 0.5, 0.8)  # fraction of the way through the track
