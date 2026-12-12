#!/usr/bin/env python3
"""Tests the folder-name detection and the moOde check in check_install.py against the simulated MPD.

  MUSICREC_DATA=<dir with library.sqlite> python tests/test_check_mpd.py
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_queue_logic as t  # noqa: E402  (also prepares a temporary embeddings database)

import store  # noqa: E402


def main():
    lib = store.open_lib()
    rels = [r[0] for r in lib.execute("SELECT rel_path FROM tracks WHERE is_best=1")]
    assert len(rels) > 1000, "needs the real library index in MUSICREC_DATA"
    mpd = t.FakeMPD({f"NAS/Music/{r}" for r in rels})
    port = t.serve_mpd(mpd)
    os.environ.update(MPD_HOST="127.0.0.1", MPD_PORT=str(port), MPD_PASSWORD="")

    import check_install as ci
    sample = ci.sample_rels(5)
    c = ci.mpd_client()
    t.check(ci.detect_prefix(c, sample) == "NAS/Music", "detects the folder name moOde uses (NAS/Music)")

    os.environ["MPD_PREFIX"] = "NAS/Music"
    ci.levels.clear()
    ci.check_mpd()
    t.check(ci.levels == ["PASS", "PASS"], "check passes with the right folder name")

    os.environ["MPD_PREFIX"] = "USB/Wrong"
    ci.levels.clear()
    ci.check_mpd()
    t.check(ci.levels == ["PASS", "FAIL"], "check fails with a wrong folder name, and says what to use")

    mpd2 = t.FakeMPD({rel for rel in rels})                 # moOde's library root IS the music folder: no prefix
    port2 = t.serve_mpd(mpd2)
    os.environ.update(MPD_PORT=str(port2), MPD_PREFIX="")
    c2 = ci.mpd_client()
    t.check(ci.detect_prefix(c2, sample) == "", "detects an empty folder name (library at the top level)")
    print(f"\nall {len(t.passed)} checks passed")


if __name__ == "__main__":
    main()
