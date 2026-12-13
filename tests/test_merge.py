"""merge_embeddings: adds only what is missing, never changes what is there."""
import os, sys, tempfile, sqlite3
from pathlib import Path
import numpy as np
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp())
os.environ["MUSICREC_DATA"] = str(TMP / "data")
import store, merge_embeddings
ok = []
def check(c, m):
    print(("  ok   " if c else "  FAIL ") + m); ok.append(c)
    if not c: sys.exit(1)
def vec(x): return np.full(4, x, dtype=np.float32)
a, b = TMP / "a.sqlite", TMP / "b.sqlite"
ca, cb = store.open_emb(a), store.open_emb(b)
store.save_vec(ca, "clap", "@Nas/x/1.wav", vec(1)); store.save_vec(ca, "clap", "@Nas/x/2.wav", vec(2))
store.save_vec(cb, "clap", "@Nas/x/2.wav", vec(9)); store.save_vec(cb, "clap", "@Nas/x/3.wav", vec(3)); store.save_vec(cb, "mert95", "@Nas/x/3.wav", vec(5))
for c in (ca, cb): c.commit(); c.close()
n = merge_embeddings.merge(b, a, "clap")
check(n == (1, 1, 1), f"adds the missing song, skips the existing one, leaves the other model out {n}")
c = sqlite3.connect(a)
check(c.execute("SELECT COUNT(*) FROM emb").fetchone()[0] == 3, "three songs now")
v = np.frombuffer(c.execute("SELECT vec FROM emb WHERE rel_path='@Nas/x/2.wav'").fetchone()[0], dtype=np.float32)
check(float(v[0]) == 2.0, "an existing embedding is not overwritten")
n = merge_embeddings.merge(b, a)
check(n[0] == 1 and n[1] == 2, f"a second run without a model adds only what is still missing {n}")
n = merge_embeddings.merge(b, a)
check(n[0] == 0, "running it again adds nothing")
bad = TMP / "bad.sqlite"; bad.write_bytes(b"not a database" * 100)
try:
    merge_embeddings.merge(bad, a); check(False, "a damaged file is refused")
except (SystemExit, sqlite3.DatabaseError):
    check(True, "a damaged file is refused")
print(f"\nall {len(ok)} checks passed")
