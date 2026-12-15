# Deeper moOde

**Listen Deeper by Avis Labs.** A player page and a next-song recommender for [moOde audio player](https://moodeaudio.org),
built on your own music library.

## Install (on the Raspberry Pi next to your music)

You need a Raspberry Pi running Raspberry Pi OS Lite **64-bit** (`uname -m` says `aarch64`), about 3 GB free, internet
access, a music folder the Pi can read, and moOde's address (for example `moode.local`). moOde itself is not changed.

1. Copy your embeddings first if you already made them on a computer (this saves days of work on the Pi):
   `rsync -av --ignore-existing data/ pi@<pi>:~/music-recommender/data/`
2. On the Pi, run one line (replace the folder with your music folder):

```bash
curl -fsSL https://raw.githubusercontent.com/sivakumar1409/moode-music-recommender/main/bootstrap.sh \
  | sudo bash -s -- --mpd-host localhost --library /mnt/NAS/<your music folder>
```

   It downloads the newest release into `~/music-recommender`, installs everything (10 to 25 minutes, the AI model is
   downloaded once and then runs offline), starts the service and runs a self-check. Run the same line again to update.
3. Open **`http://<pi address>:8780/`** in any browser (phone, tablet or computer).
4. Check it: `musicrec check` (PASS / WARN / FAIL for every part) and `musicrec status`.

Later updates: System tab, **Update now** (installs the newest release and rolls back by itself if it fails).
Full guide, options and troubleshooting: [`deploy/README.md`](deploy/README.md). Version history: [`CHANGELOG.md`](CHANGELOG.md).

## What Deeper moOde does

Deeper moOde is a second page for moOde, running on your Pi, that plays your library and chooses what comes next by how
the music **sounds**, not by what a streaming service wants you to hear.

- **Player.** Now playing with the cover and its format (FLAC, bit depth, sample rate, which drive), a queue, and
  playlists. One page that works on a phone, a tablet and a large screen, and updates the moment anything changes in moOde.
- **Library search.** One search box for songs, albums, artists and folders, with filters, a top result, *Play all* and
  *Start radio*. Several drives (NAS, USB) are searched together.
- **Next song, picked for you.** Every song in your library is turned into a numeric "sound fingerprint" with an AI audio
  model (CLAP). The recommender keeps songs queued that sound like what is playing, avoids repeats and back-to-back
  songs by the same artist, and adds a little variety. *Up next* shows each pick with a match score and the reason.
- **It learns from you.** Skips, finished songs, **More like this** and **Less like this**, artists, albums and the time of
  day gently shift the choices. Everything stays on your Pi.
- **You stay in control.** An Auto-recommend switch turns the queue filling on or off; you can use the page as a plain player.
- **Looks after the Pi.** The embedder processes only new songs, never while music is playing. The System tab shows CPU,
  memory and temperature, and what is using them. Data can be backed up and restored.

Your music never leaves your network: the fingerprints, the play history and the AI model all live on your own Pi.

## For developers: what is in this folder

| File | Job |
|---|---|
| `scan_library.py` | Index the library (tags, durations), merge FLAC/MP3/WAV copies of the same song. Incremental. |
| `embed.py` | Turn each song into a vector with a chosen model. Resumable. Same code will run on the Pi for new songs. |
| `compare_models.py` | Benchmark two models against each other. |
| `recommender.py` | Next-song scoring: similarity to now-playing + recent session, artist spacing, no repeats, a little exploration. |
| `selftest.py` | Checks that need no AI model (audio decoding, fake-embedding end-to-end run). |

| `update.py` | One scheduled job: scan, and embed only if something is new. Skips while music plays and stops at once if music starts. |
| `player.py`, `ui/app.html` | The player page (home page, port 8780): now playing, queue, browse folders/artists/albums, search, playlists, cover art, "more like this". One page that loads once; updates are pushed to it. |
| `drives.py` | Finds other mounted drives (USB disks, NAS shares), tracks which are online, and names their songs `@drive/path`. |
| `backup_data.py`, `restore_data.py` | Download your data as a zip (control page or `musicrec backup`); restore adds only what is missing, never overwrites. |
| `eventlog.py` | Full listening record in `data/events.sqlite`: every play, skip, pause, seek, queue change, and each recommendation with its top-20 candidates and score parts. |
| `export_data.py` | `python export_data.py --out DIR` writes the record as CSV/JSON for offline replay and tuning. |
| `taste.py` | Learns from `data/plays.sqlite` (skips, finished songs, artists, album folders, time of day) and nudges the scores. |
| `musicrec_app.py` | The always-on program: recommender + moOde helper + control page in one process (one port, 8780). |
| `server.py`, `moode_helper.py`, `webui.py` | The parts `musicrec_app.py` is made of (the recommender, the helper that keeps 2 songs queued and logs plays to `data/plays.sqlite`, the control page). |
| `check_install.py`, `install.sh`, `uninstall.sh`, `bin/musicrec`, `deploy/` | Installation on the Pi: see `deploy/README.md`. |
| `tests/` | Tests of the queue rules and moOde checks against a simulated moOde. |

Learning from your skips and plays is built in (`taste.py`, see "Learning" in `deploy/README.md`).

## Setup on the Mac (once)

Easiest: double-click `setup_mac.command` in Finder. It does everything below (creates `.venv`, installs, runs all
the checks) and saves its output in `setup_mac.log`. By hand:

```bash
brew install ffmpeg            # if you do not have it
cd ~/MyFiles/Work/PersonalWorkspace/moode-music-recommender
python3 --version              # must be 3.9 - 3.12 (torch 2.2.2 is the last Intel-Mac build)
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

If your python3 is 3.13, install 3.12 (`brew install python@3.12`) and use `python3.12 -m venv .venv`.

## Run

```bash
python scan_library.py                     # a few minutes; indexes ~10k files
python selftest.py decode                  # confirms ffmpeg can read all your formats (incl. DSD)

python embed.py --model mert95 --limit 20  # smoke test: first run downloads the model
python embed.py --model mert95 --limit 500 # benchmark sample
python embed.py --model clap   --limit 500 # the SAME 500 songs
python compare_models.py mert95 clap

python recommender.py --model clap search "some title"
python recommender.py --model clap next "some title" -k 10
```

The embed step prints songs/second and time left, so after the 500-song run you can estimate the full library.
Run the full pass overnight with `python embed.py --model <winner>` (resume with the same command if interrupted).

## Notes

- Identity of a song = its path relative to the library root, so the Pi (with its own mount path) can share the
  same `data/` files. Set `MUSICREC_LIBRARY` to the library path on that machine.
- Never mix models: vectors from different models cannot be compared. `embeddings.sqlite` stores the model name
  and library versions next to the vectors.
- Duplicate detection is by normalised title + duration, which is a heuristic. Check `data/library.sqlite`
  (`select * from tracks order by group_id`) if two different songs got merged or copies were missed.
