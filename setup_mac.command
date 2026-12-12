#!/bin/bash
# Double-click this file in Finder. It creates the dedicated Python environment (.venv) in this folder, installs
# everything, and runs all the checks. Everything it prints is also saved in setup_mac.log (next to this file).
cd "$(dirname "$0")" || exit 1
exec > >(tee setup_mac.log) 2>&1

FAILED=0
step() { printf '\n==== %s\n' "$*"; }
finish() {
  echo
  if [ "$FAILED" = 0 ]; then echo "RESULT: ALL OK"; else echo "RESULT: $FAILED step(s) failed (see FAILED lines above)"; fi
  read -r -p "Finished. Press Enter to close this window. "
  exit "$FAILED"
}
stop() { echo "FAILED: $*"; FAILED=$((FAILED + 1)); finish; }
run() {  # run a check and count a failure instead of stopping
  echo "---- $*"
  "$@"
  rc=$?
  if [ $rc -ne 0 ]; then echo "FAILED (exit code $rc): $*"; FAILED=$((FAILED + 1)); fi
}

echo "folder: $PWD"; date

step "1/5  Python (3.9 to 3.12 is needed: the last PyTorch build for Intel Macs)"
PYBIN=""
for c in python3.12 python3.11 python3.10 python3.9 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if (3, 9) <= sys.version_info[:2] <= (3, 12) else 1)' 2>/dev/null; then
    PYBIN="$(command -v "$c")"; break
  fi
done
[ -n "$PYBIN" ] || stop "no Python 3.9-3.12 found. Install one with:  brew install python@3.12   then double-click this file again."
echo "using $PYBIN ($("$PYBIN" --version))"
command -v ffmpeg >/dev/null 2>&1 && command -v ffprobe >/dev/null 2>&1 || stop "ffmpeg is missing. Install it with:  brew install ffmpeg"
echo "ffmpeg found"

step "2/5  Dedicated environment: $PWD/.venv"
if [ ! -x .venv/bin/python ]; then "$PYBIN" -m venv .venv || stop "could not create .venv"; else echo ".venv already exists, reusing it"; fi
.venv/bin/python -m pip install --upgrade pip || stop "pip upgrade failed"

step "3/5  Installing the libraries (PyTorch is large: several minutes the first time)"
.venv/bin/python -m pip install -r requirements.txt || stop "pip install failed"
.venv/bin/python -c "import numpy, torch, transformers, mutagen, mpd; print('torch', torch.__version__, '| transformers', transformers.__version__, '| numpy', numpy.__version__)" \
  || stop "the libraries do not import"

step "4/5  AI model (downloads only if it is not already on this Mac)"
.venv/bin/python -c "import embed; embed.Embedder('clap'); print('model ready')" || { echo "FAILED: model could not be loaded"; FAILED=$((FAILED + 1)); }

step "5/5  Checks"
export MUSICREC_DATA="$PWD/data"
run .venv/bin/python selftest.py fake
run .venv/bin/python selftest.py decode
run .venv/bin/python tests/test_queue_logic.py
run .venv/bin/python tests/test_check_mpd.py
run .venv/bin/python tests/test_update_playback.py
HF_HOME="${HF_HOME:-$HOME/.cache/huggingface}" run .venv/bin/python check_install.py

finish
