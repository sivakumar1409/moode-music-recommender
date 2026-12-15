## One-line install (no git needed)

On the Pi, from your normal user:

```
curl -fsSL https://raw.githubusercontent.com/sivakumar1409/moode-music-recommender/main/bootstrap.sh \
  | sudo bash -s -- --mpd-host localhost --library /mnt/NAS/<your music folder>
```

It downloads the code into `~/music-recommender`, then runs `install.sh` with the same options.
Copy `data/` from the Mac first (`rsync -av --ignore-existing data/ pi@<pi>:~/music-recommender/data/`; the folder
is created by the installer, so run the installer once or `mkdir -p` it first).
Re-running the same line updates the code and keeps `data/`, the venv and `musicrec.env`.
Private repository: add `GITHUB_TOKEN=<token with read access>` (see the comments in `bootstrap.sh`).

# Installing on the NAS Raspberry Pi (Raspberry Pi OS Lite, 64-bit)

Two programs run on that Pi, next to the NAS and qBittorrent:

| Part | Runs | Job |
|---|---|---|
| **musicrec** (`musicrec_app.py`) | always (one service, one port, 8780) | The recommender (keeps the embeddings in memory, answers "what next?" in milliseconds, reloads by itself when new songs are embedded), the moOde helper (keeps the queue topped up, logs plays and skips) and the control page, all in one process. |
| **Embedder** (`update.py`) | every 2 hours, by a timer, or by the Start button on the control page | Scans the music folder; only if something is new, embeds it. Never while music plays (see below). Lowest priority, with CPU and memory caps. **Only one embedder ever runs**: a second start, scheduled or manual, is ignored while one is going. |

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
musicrec logs        # live log of the program and the embedder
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
- If it has no embeddings yet, the helper retries quietly; moOde keeps playing normally.

## The embedder never competes with your music

Every 2 hours the timer starts `update.py`, which asks the player (MPD) what it is doing:

- **Music is playing:** this run is skipped completely. The next attempt is 2 hours later.
- **Nothing is playing:** it scans, and embeds if there is something new. While it works, a watcher checks the
  player every 5 seconds. As soon as a song starts, the scan or embedding is killed on the spot, including the
  audio decoder it started, so the Pi is free again within about 5 seconds. Every song is saved the moment it is
  embedded, so only the song in progress is lost, and the next run continues where it stopped.
- If you listen a lot, the work simply happens in the gaps; `musicrec status` shows how many songs are still waiting.
- If the player cannot be reached, it counts as "not playing". Without `MPD_HOST` (e.g. on the Mac) there is no check.
- To run it right now regardless of the player: `musicrec update --force` (it will not stop when music starts). **Expect the music to break up**: embedding reads huge files over the network and uses the CPU the player needs. The command shows this warning and asks you to type `yes` (`--yes` skips the question). The control page asks you to tick "I understand" first.
  The log of every run is `data/update.log`.

On the moOde Pi itself, install with `--mpd-host localhost` so the check talks to the local player.

## Settings and everyday changes

All settings are in `~/music-recommender/musicrec.env`. After editing:
`sudo systemctl restart musicrec`.
`MUSICREC_QUEUE_AHEAD` changes how many songs are kept queued; `MPD_PREFIX` is moOde's folder name for your music.
To change how often it scans: edit `/etc/systemd/system/musicrec-update.timer`, then `sudo systemctl daemon-reload`.
Run a scan right now: `musicrec update`.

## If something is wrong

| What you see | Meaning and fix |
|---|---|
| `FAIL moOde finds only 0 of 5 sample songs` | Wrong `MPD_PREFIX`. The check prints the value it thinks is right: put it in `musicrec.env` and restart it (`sudo systemctl restart musicrec`). |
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

## The address with no port number (deeper.local)

The installer also makes the player open at `http://deeper.local/`. It adds two small things, and changes nothing of moOde's:

- a separate nginx site file (`musicrec-alias.conf`, next to moOde's own in `/etc/nginx/sites-enabled/`) that sends requests
  for `deeper.local` on port 80 to the player on 8780; every other name still reaches moOde. It is tested with `nginx -t`
  first and taken back if nginx refuses it;
- a service `musicrec-alias` that announces `deeper.local` on the network with the Pi's current address (needs
  `avahi-utils`, which the installer adds).

Options: `--alias NAME` for another name, `--no-alias` to skip. Everything is removed by `sudo bash deploy/alias.sh remove`
(also done by `uninstall.sh`). `musicrec check` tests both parts. `.local` names do not work on every device (some Android
browsers); `http://<pi>:8780/` always works. If a moOde update rewrites its nginx setup, run the installer again.

## Control page

`http://<pi>.local:8780` (next to moOde's own page) shows whether the program, the helper and the embedder are
running, the player's state, how many songs are embedded and waiting, the embedder's log and the last plays.

There is one embedder, shared by the schedule and the page. If the scheduled run is going when you open the page,
the page shows it (started by "schedule", step, songs done of total, time left) and its Stop button stops it. If you
start it from the page, a scheduled run that comes due meanwhile is ignored, and the Start button stays disabled until
it ends. "Run even while music is playing" ignores the player check for that one run. "Reload recommender data" makes
the program reread the embeddings now.

It has no password, so anyone on your network can start or stop the embedder. To keep it to the Pi itself set
`MUSICREC_HOST="127.0.0.1"` in `musicrec.env` and `sudo systemctl restart musicrec`. The port is `MUSICREC_PORT`.
On the Mac: `source .venv/bin/activate; MPD_HOST=moode.local MPD_PREFIX=@leaf python musicrec_app.py`, then open
`http://localhost:8780`.

## Learning from what you play and skip

It starts working with your first skip and gets better with use. Everything is scored on the same scale as the sound
similarity, where the best pick leads the 10th best by about 0.04 and the 50th by about 0.08 (on your first 636 songs;
a bigger library packs songs closer, so the same number moves a song further). Effects fade with time.

| What you do | What happens | Size |
|---|---|---|
| Skip a song within 30 s (or 20% of it) | that song is pushed far down (gone for weeks, half-way back after 21 days); never queued again this session; stops steering the next picks | -0.25 each, up to -0.50 |
| ... and the songs that sound closest | the 30 nearest songs are pushed down, nearest most; queued songs we added that are among them are swapped out at once | up to -0.06 |
| Skip later (before 80% of the song) | the same, but weak | -0.05 |
| Skip most of an artist's songs | all their songs go down (3+ plays, more than 40% skipped) | up to -0.08 |
| Skip most of a folder (a film's soundtrack) | the same for the album folder | up to -0.05 |
| Play to the end (or 80%) | counts as liked: lifts the artist (5+ plays, 60%+ finished) and the folder | up to +0.04 / +0.03 |
| Play the same song to the end 3+ times, never skipping it | favourite | +0.02 per 3 plays, up to +0.04 |
| Your overall taste | songs that sound like what you finish go up, like what you skip go down; fades in over the first ~50 plays | up to about +-0.08 |
| Time of day | what you finish at about this hour on this kind of day (weekday or weekend) goes up; needs 10+ such plays | up to about +0.04 |
| Pause or stop | nothing | 0 |

Everything older than 90 days is ignored. The control page has a Learning card (what it has learned, which songs are
pushed down, a switch to turn learning off and on). To change any number, put it in `data/taste.json` (for example
`{"song_early_skip": -0.15, "neighbour_skip": 0}`); it is picked up within seconds. The names and defaults are at the top of
`taste.py`. Songs with no artist tag (or "Unknown artist") are left out of the artist rule; the folder rule covers them.

## Data kept (for tuning later)

The helper records everything it sees from moOde, so algorithms and settings can be changed and replayed offline:

- `data/events.sqlite`: `events` (play_start/play_end with how it ended and who started it, pause, resume, seek, volume, mode changes, every queue add/remove/reorder, yours and the recommender's), `picks` (each recommendation: the context, exclusions, chosen songs and the top 20 candidates with their score parts) and `algo` (the settings in force at the time).
- `data/plays.sqlite`: one row per song played, with position reached, end reason, pauses, seeks and session.
- Export with `python export_data.py --out DIR` (events.csv, picks.csv, plays.csv, algo.json); it only reads.

Limits: the helper polls every 2 s, so pauses and seeks are accurate to about 2 s; `played` is the position reached; nothing is recorded while the helper is not running (`helper_start` / `mpd_lost` events mark the gaps). Back up `data/` now and then, because SD cards fail.

## More than one drive

Besides `--library`, the scan looks at every drive that is mounted under `/media` (USB disks) and `/mnt/NAS` or `/mnt` (shares) and indexes any that holds music. Songs on those drives are named `@<drive folder name>/<path>` in the index and the play log; the main library keeps plain names, so nothing already recorded changes.

- **Away:** the control page (Drives card) and the recommender notice an unplugged drive within about 30 seconds. Its songs are skipped (a song that also exists on another drive is played from that copy), queued songs from it are not added, and nothing is deleted. A share that is down usually leaves an empty folder: that is treated as "away", never as "everything deleted".
- **Back:** songs return at once, with no re-embedding and with their history.
- **Gone for good:** after `MUSICREC_MISSING_DAYS` (30) a drive's songs, and files deleted from a drive that is still there, are dropped from the index. Embeddings are kept, so a return later costs no embedding time.
- **moOde names:** `USB/<name>` for USB disks and `NAS/<name>` for shares; with `MPD_PREFIX=@leaf` songs are matched by album folder and file name as usual.
- **No main library needed:** `--library` is optional. Without it only the drives found automatically are indexed, and `MPD_PREFIX` defaults to `@leaf` (songs matched by album folder and file name).
- **Limits:** a drive that holds your main library folder (for example the NAS share that contains `--library`) is not indexed a second time, so other folders on that same share are not seen; point `--library` at the share's top folder. Switch it off with `--no-auto-drives` or `MUSICREC_AUTO_DRIVES=0`.

## Logs

- `data/logs/musicrec.log`: the recommender, moOde helper and control page, in full detail (every moOde event, each recommendation with its top candidates, what learning changed). `musicrec logs` follows it.
- `data/update.log`: the scan and embedding runs, every line of their output. `musicrec logs update` follows it.
- Both rotate every day (`musicrec.log.2026-12-12`, ...) and files older than 7 days are deleted (`MUSICREC_LOG_DAYS`). The console / journal stays at INFO (`MUSICREC_LOG_LEVEL`); the file level is `MUSICREC_LOG_FILE_LEVEL` (DEBUG).
- The listening record (`data/events.sqlite`, `data/plays.sqlite`) is data, not logs: it is kept, because it is what future tuning learns from.

## Your data: download, reinstall, restore

- **Download:** the control page has a "Your data" card with two buttons: listening data (events, plays, settings, plus spreadsheets) and everything (adds the library index and embeddings). From a terminal: `musicrec backup [--all]`. The copies are consistent even while music plays.
- **Reinstalling keeps it:** the installer never deletes or overwrites `data/`. It reports what it found ("Found existing data ... kept and used") and the program carries on adding to the same databases. The old `musicrec.env` is saved as `musicrec.env.bak`. `uninstall.sh` keeps `data/` too.
- **Keep it somewhere else:** `--data DIR` puts the data in DIR (for example on a USB disk, which survives an SD-card failure); an existing one there is used.
- **Restore:** `musicrec restore FILE.zip` (or `sudo bash install.sh --restore FILE.zip`) adds the databases that are missing. A database that already exists is never replaced or merged; to replace one on purpose, move it away yourself first.
- Copying from your Mac with rsync: use `--ignore-existing`, so nothing already on the Pi is overwritten.

## The player page

`http://<pi>:8780/` is now a player: **Player** (now playing, seek, volume, shuffle/repeat/single/consume, the queue with the recommender's songs marked), **Library** (folders, artists, albums, search; play, play next, add, "start radio from this song"), **Playlists** (save the queue, load, rename, delete, add songs) and **Recommender** (the status page, also at `/status`). It talks to moOde's MPD directly, so it works while moOde's own page is slow.

It is one page that loads once: after that it only calls small API routes (`/api/player/...`), and changes made anywhere (moOde's own page, a phone app, the helper) are pushed to it over a single event stream, so nothing polls. A reload costs a "304 Not Modified". It needs `MPD_HOST` to be set; without it the Player tabs say so.

Output device, volume type and NAS mounting come in a later step and will use moOde's own interfaces.

## Troubleshooting: "No space left on device" while installing

On a Pi, plain `pip install torch` downloads several GB of NVIDIA CUDA packages that a Pi cannot use, and unpacks them into `/tmp`, which on moOde lives in memory. `install.sh` avoids both: it installs the small CPU-only PyTorch and gives pip a temporary folder on the disk. If an earlier run left a half-finished `.venv` full of NVIDIA packages, the installer removes it and starts again.

## Embedding the NAS on a faster computer

Embedding is slow on a Pi (about 7 s per song). You can do it on a laptop and bring the result over. On the laptop, with the NAS mounted (for example at `/Volumes/media`), name the folder the Pi calls `Nas` and use a separate data folder, so the laptop's own data is untouched:

    export MUSICREC_DATA=$HOME/nas-embed-data MUSICREC_LIBRARY="" MUSICREC_AUTO_DRIVES=0
    export MUSICREC_EXTRA_DRIVES="Nas=/Volumes/media/audio/hq_audio/HQ_Best"     # name=folder, ';' between several
    python scan_library.py && python embed.py --model clap

Copy `~/nas-embed-data/embeddings.sqlite` to the Pi, then on the Pi: `musicrec merge FILE.sqlite --model clap`. It only adds songs that are missing and never overwrites. Run `musicrec update` afterwards to embed whatever is left.

If the same songs have different folder paths on the two machines (for example the laptop's own library and the Pi's NAS), match them by album folder, file name and length instead. Copy the laptop's `embeddings.sqlite` **and** `library.sqlite` to the Pi, then:

    musicrec merge ~/laptop-embeddings.sqlite --library ~/laptop-library.sqlite --model clap


## Updating from the page ("Update now")

The **System** tab has a *Software update* card: it shows the installed version number and the newest **release** on GitHub, and
**Update now** downloads that release and installs it. Releases, not branches: pushing to `main` changes nothing on installed
copies until you publish a new release (see "Versions and releases" below). What happens, in order:

1. Looks up the newest release, downloads it and checks it (a bad or incomplete download, or a release whose `VERSION` does not
   match its tag, changes nothing).
2. Saves the current code to `data/previous-code.tgz`.
3. Unpacks the new code over the old. `data/`, `.venv`, `hf_cache` and `musicrec.env` are never touched.
4. Runs `install.sh --quick`: Python packages, service files, restart. No apt, no model download, no library scan.
5. Waits for the app to answer again. If it doesn't, or the install fails, the previous code is put back and the page says so.

Music keeps playing during an update (MPD is separate), but the page is gone for about a minute. It is refused while the
embedder runs. Progress: `data/selfupdate.json`; log: `data/selfupdate.log`.

- A copy that is already at the newest version (or newer, such as a development copy) is left alone: it is never downgraded.
- It needs the service files from the installer: run the installer command once more after the first install of this feature
  (the button then works). The sudo rule allows exactly one more command: starting `musicrec-selfupdate.service`.
- Anyone on your network who can open the page can start an update (as with the embedder buttons). The only source is the
  GitHub repository above, over HTTPS.

## Versions and releases

The version is a number, `MAJOR.MINOR.PATCH`, written in the file `VERSION` (for example `1.2.0`). The About card and the page
footer show it; `GET /api/version` returns it. A **release** is a git tag `v1.2.0` (with a GitHub Release page if you like).
Fresh installs (`bootstrap.sh`) and the page's **Update now** both take the newest release, never an unfinished state of `main`.

- **Patch** (1.2.1): fixes. **Minor** (1.3.0): new features. **Major** (2.0.0): something that needs action from you
  (for example a change of data format).
- While you work, add a line to `CHANGELOG.md` under `## Unreleased` for each change.
- To release, from `main` with a clean tree: `./release.sh minor` (or `patch`, `major`, or an exact number like `1.4.0`).
  It runs the tests, writes the number into `VERSION`, dates the changelog, commits "Release 1.3.0" and tags `v1.3.0`.
  Then `git push origin main v1.3.0`, or run it with `--push` (asks first, and creates the GitHub Release from the changelog notes
  if the `gh` tool is installed). A plain tag is enough for updates; the Release page only adds the notes shown on the update card.
- `./release.sh ... --allow-branch` releases from another branch (for a trial); `--skip-tests` skips the test run.
- Until the first release exists, the update card says "No release has been published yet", and `bootstrap.sh` falls back to `main`.
- Copies installed before version numbers (their `VERSION` holds a commit id) show "no version number" and are offered the newest
  release once. The installer command has to be run once for the new updater to take over.
