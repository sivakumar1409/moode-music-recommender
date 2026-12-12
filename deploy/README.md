## One-line install (no git needed)

On the Pi, from your normal user:

```
curl -fsSL https://raw.githubusercontent.com/sivakumar1409/moode-music-recommender/main/bootstrap.sh \
  | sudo bash -s -- --mpd-host localhost --library /mnt/NAS/<your music folder>
```

It downloads the code into `~/music-recommender`, then runs `install.sh` with the same options.
Copy `data/` from the Mac first (`rsync -av data/ pi@<pi>:~/music-recommender/data/`; the folder
is created by the installer, so run the installer once or `mkdir -p` it first).
Re-running the same line updates the code and keeps `data/`, the venv and `musicrec.env`.
Private repository: add `GITHUB_TOKEN=<token with read access>` (see the comments in `bootstrap.sh`).

# Installing on the NAS Raspberry Pi (Raspberry Pi OS Lite, 64-bit)

Three parts run on that Pi, next to the NAS and qBittorrent:

| Part | Runs | Job |
|---|---|---|
| **Embedder** (`update.py`) | every 2 hours, by a timer | Scans the music folder; only if something is new, embeds it. Never while music plays (see below). Lowest priority, with CPU and memory caps. |
| **Recommendation server** (`server.py`) | always | Keeps the embeddings in memory and answers "what next?" in milliseconds. Reloads by itself when the embedder adds songs. |
| **moOde helper** (`moode_helper.py`) | always | Watches moOde and keeps the queue topped up (rules below). Logs every play and skip. |

moOde itself stays a pure music player and is not touched.

## Before you start

- Raspberry Pi OS **Lite 64-bit** on the NAS Pi (`uname -m` must say `aarch64`), internet access, about 3 GB free.
- The Pi can read your music folder, laid out the same way as on the Mac (only the top folder may differ).
- moOde's MPD accepts connections from other machines (it does by default). Know moOde's address, e.g. `moode.local`.

## 1. Copy the project from the Mac (includes the embeddings you already made)

```bash
rsync -av --exclude .venv --exclude hf_cache --exclude __pycache__ \
  ~/MyFiles/Work/PersonalWorkspace/moode-music-recommender/ pi@NAS-PI.local:~/music-recommender/
```

Copying `data/` is what makes this fast: it carries the library index and every embedding the Mac computed.
Without it the Pi would have to embed the whole library itself, which takes days.

## 2. Install

```bash
ssh pi@NAS-PI.local
cd ~/music-recommender
sudo bash install.sh
```

It asks for three things: the music folder on this Pi, moOde's address, and (only if it cannot detect it) the folder
name moOde uses for your music, such as `NAS/Music`. Then it does everything else by itself, taking about 10-25 minutes:

1. checks the machine (64-bit, free space, Python)
2. installs ffmpeg and the Python tools with apt
3. creates a Python environment and installs PyTorch and the other libraries
4. **downloads the AI model once**; from then on the services run fully offline
5. looks up moOde's folder name for your music
6. writes your settings to `musicrec.env`
7. installs and starts the services, and switches the 2-hourly timer on (see the note below)
8. runs a self-check, including re-embedding one song to confirm this Pi produces the same numbers as the Mac

Everything it prints is also saved in `install.log`. You can run it again at any time: it keeps your settings.

To skip the questions: `sudo bash install.sh --yes --library /mnt/nas/Music --mpd-host moode.local`
(`bash install.sh --help` lists the options).

**The timer:** if more than 300 songs still need embedding, the installer does not switch the timer on, because the
first big run on a Pi takes days. Copy `data/` from the Mac as in step 1, or accept the long run with
`sudo systemctl enable --now musicrec-update.timer`.

## 3. Check it

```bash
musicrec check       # PASS / WARN / FAIL for every part, with the fix next to each FAIL
musicrec status      # services, songs indexed and embedded
musicrec logs        # live log of all three parts
musicrec recent      # last plays: finished or skipped, and whether the recommender queued them
```

## How the queue is managed

The helper checks moOde every 2 seconds. Let *upcoming* be the number of songs queued after the one playing:

- If *upcoming* is below 2, it asks the server for the next song(s) and appends them, so the recommender never has more than
  2 songs queued ahead.
- When the second-last song of the queue starts playing, one more is added. At the very start (nothing queued after the
  first song) it adds two.
- When you skip, the next song is already there, and another is added right after.
- Each suggestion is chosen after the last song in the queue, taking the recent listening into account, so the songs
  flow from one to the next. Songs from the last 30 or so are never repeated, and the same artist twice in a row is discouraged (not forbidden).
- Songs you queue yourself count as upcoming songs: nothing is added while you still have 2 or more queued.
- It leaves alone radio streams and anything outside your library, and it does nothing while moOde is stopped or in
  MPD *random* mode (the order would be unpredictable).
- If the server is down or has no embeddings yet, the helper retries quietly; moOde keeps playing normally.

## The embedder never competes with your music

Every 2 hours the timer starts `update.py`, which asks the player (MPD) what it is doing:

- **Music is playing:** this run is skipped completely. The next attempt is 2 hours later.
- **Nothing is playing:** it scans, and embeds if there is something new. While it works, a watcher checks the
  player every 5 seconds. As soon as a song starts, the scan or embedding is killed on the spot, including the
  audio decoder it started, so the Pi is free again within about 5 seconds. Every song is saved the moment it is
  embedded, so only the song in progress is lost, and the next run continues where it stopped.
- If you listen a lot, the work simply happens in the gaps; `musicrec status` shows how many songs are still waiting.
- If the player cannot be reached, it counts as "not playing". Without `MPD_HOST` (e.g. on the Mac) there is no check.
- To run it right now regardless of the player: `musicrec update --force` (it will not stop when music starts).
  The log of every run is `data/update.log`.

On the moOde Pi itself, install with `--mpd-host localhost` so the check talks to the local player.

## Settings and everyday changes

All settings are in `~/music-recommender/musicrec.env`. After editing:
`sudo systemctl restart musicrec-server musicrec-helper`.
`MUSICREC_QUEUE_AHEAD` changes how many songs are kept queued; `MPD_PREFIX` is moOde's folder name for your music.
To change how often it scans: edit `/etc/systemd/system/musicrec-update.timer`, then `sudo systemctl daemon-reload`.
Run a scan right now: `musicrec update`.

## If something is wrong

| What you see | Meaning and fix |
|---|---|
| `FAIL moOde finds only 0 of 5 sample songs` | Wrong `MPD_PREFIX`. The check prints the value it thinks is right: put it in `musicrec.env` and restart the helper. |
| `FAIL cannot connect to MPD` | Wrong `MPD_HOST`/`MPD_PORT`, moOde is off, or MPD has a password (`MPD_PASSWORD`). |
| Helper log says `MPD random mode is on` | Turn random off in moOde; the helper adds nothing while it is on. |
| `WARN no 'clap' embeddings yet` | Copy `data/` from the Mac (step 1), or run `musicrec update`. |
| `WARN ... similarity 0.9x` in the self-check | The Pi and the Mac gave slightly different numbers. Small differences are normal; below 0.9 means mixed library versions, so re-embed on one machine. |
| Songs from the Mac index all look new after the first scan | The folder layout differs from the Mac's, so paths do not match. Fix the layout or the `MUSICREC_LIBRARY` folder. |
| Pi runs hot or the NAS feels slow during a scan | Lower `CPUQuota` / `OMP_NUM_THREADS` in `/etc/systemd/system/musicrec-update.service`, or add a heatsink or fan. |

## Remove it

```bash
sudo bash uninstall.sh            # removes the services, keeps your data
sudo bash uninstall.sh --purge    # also removes the Python environment, the model and the settings
```

## Control page

`http://<pi>.local:8780` (next to moOde's own page) shows whether the server, the helper and the embedder are
running, the player's state, how many songs are embedded and waiting, the embedder's log and the last plays.
Buttons start and stop the embedder by hand ("run even while music plays" ignores the player check) and make
the server reload its data. It has no password, so anyone on your network can use those buttons; to keep it to
the Pi itself set `MUSICREC_UI_HOST="127.0.0.1"` in `musicrec.env` and `sudo systemctl restart musicrec-ui`.
The port is `MUSICREC_UI_PORT`. On the Mac: `source .venv/bin/activate; python webui.py`, then open
`http://localhost:8780`.
