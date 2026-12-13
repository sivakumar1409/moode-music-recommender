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
# --- the same songs under different folders: matched by album folder + file name and length
print("matching by album folder + file name")
sl, dl = TMP / "src_lib.sqlite", TMP / "dest_lib.sqlite"
for p, rows in ((sl, [("WAV-FLAC/special/PUJAK/Monishaa En Monalisa/Track No04.wav", 240.0),
                      ("MP3/movie/Guru/01 - Song.mp3", 200.0), ("MP3/other/Same/01.mp3", 100.0), ("MP3/only here/x.mp3", 50.0)]),
                (dl, [("@Nas/Monishaa En Monalisa/Track No04.wav", 240.5), ("@Nas/Guru/01 - Song.mp3", 260.0),
                      ("@Nas/Same/01.mp3", 100.0), ("@Nas/Same/01.mp3 copy", 100.0)])):
    c = sqlite3.connect(p); c.execute("CREATE TABLE tracks(rel_path TEXT, duration REAL)")
    c.executemany("INSERT INTO tracks VALUES (?,?)", rows); c.commit(); c.close()
se, de = TMP / "src_emb.sqlite", TMP / "dest_emb.sqlite"
c = store.open_emb(se)
for rel, x in (("WAV-FLAC/special/PUJAK/Monishaa En Monalisa/Track No04.wav", 1), ("MP3/movie/Guru/01 - Song.mp3", 2),
               ("MP3/other/Same/01.mp3", 3), ("MP3/only here/x.mp3", 4)):
    store.save_vec(c, "clap", rel, vec(x))
c.commit(); c.close()
store.open_emb(de).close()
r = merge_embeddings.merge_by_name(se, sl, de, dl, "clap")
check(r[0] == 2 and r[1] == 2, f"the same album folder + file name and length is matched ({r})")
c = sqlite3.connect(de)
names = {x[0] for x in c.execute("SELECT rel_path FROM emb")}
check("@Nas/Monishaa En Monalisa/Track No04.wav" in names, "the song gets the name it has on this machine")
check("@Nas/Guru/01 - Song.mp3" not in names, "a different length (another recording) is not matched")
r = merge_embeddings.merge_by_name(se, sl, de, dl, "clap")
check(r[0] == 0, "running it again adds nothing")
print(f"\nall {len(ok)} checks passed")
