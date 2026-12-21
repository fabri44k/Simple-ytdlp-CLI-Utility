# ytm_utility.py

Downloads fully tagged audio files from YouTube Music (title, artists, album, track number,
year, cover and lyrics) to the `music_dir` of the config. Three modes:

- **`-p`, `--playlist`**: syncs the playlists listed in the config, Liked included. Every run
  downloads the new tracks, writes one `.m3u8` per playlist in the YouTube Music order, and
  deletes the tracks that are no longer in any tracked playlist.
- **`-s`, `--search`**: searches a track, album or playlist and downloads it.
- **`-u`, `--url`**: downloads the track, album or playlist of a YouTube Music URL.

The audio is the stream YouTube serves, Opus (`.opus`) or AAC (`.m4a`), extracted as is with no
re-encoding. YouTube Premium is not required.

## Requirements

- Python 3.11+ (for `tomllib`).
- `ytmusicapi` and `mutagen`: `pip install --user ytmusicapi mutagen`, or run the script with
  `uv run ytm_utility.py`, which reads the dependencies from the script header.
- `yt-dlp` and `ffmpeg` in your `PATH`. Keep yt-dlp up to date.

## Quick start

```sh
cp ytm_utility.example.toml ytm_utility.toml   # then edit music_dir and [[playlists]]
./ytm_utility.py --auth                        # create the login file (optional)
./ytm_utility.py --list                        # list your playlists with their IDs
./ytm_utility.py -p -n                         # sync dry run: show what would happen
./ytm_utility.py -p                            # sync
./ytm_utility.py -s                            # search and download
./ytm_utility.py -u                            # download from a URL
```

```
ytm_utility.py [-p | -s | -u | --list | --auth] [-c CONFIG] [-n] [-V]
```

| Option | |
|---|---|
| `-p`, `--playlist` | sync: download new tracks, write the `.m3u8` files, delete removed tracks |
| `-s`, `--search` | search a track, album or playlist and download it |
| `-u`, `--url` | download a track, album or playlist from a URL |
| `--list` | list your library playlists with ID and track count (login required) |
| `--auth` | create the login file |
| `-c`, `--config` | TOML config file; default `ytm_utility.toml` next to the script |
| `-n`, `--dry-run` | with `-p`: show what would be downloaded and deleted, without changing anything |
| `-V`, `--version` | show the version |

Without options the help is shown.

Exit codes: `0` success, `1` a track or playlist failed, `130` interrupted with Ctrl-C.

## Login

The login is only used to read playlists; yt-dlp downloads stay anonymous unless you add
arguments such as `--cookies` to `ytdlp_args`. `--auth` asks for the request headers of a logged-in
browser session:

1. open https://music.youtube.com, logged in;
2. open the developer tools (F12) > **Network** tab, filter by `browse`;
3. click **Library**: a POST request to `browse` appears;
4. copy its request headers (Firefox: right click > Copy Value > Copy Request Headers;
   Chrome: Headers > Request Headers, select all);
5. paste them in the terminal and press Ctrl-D on an empty line.

The file is saved to `auth_file` with mode 600 and stays valid until you log out of that browser
session; when it expires, run `--auth` again.

> **The login file grants access to your Google account.** Keep it out of the repo and of
> `music_dir`, and never share it.

Without a login file, the script continues anonymously (`-p` prints a warning): public and
unlisted playlists work normally, while `LM` (Liked) and private playlists fail. Search works
without login.

## Search and URL downloads (`-s`, `-u`)

Both are one-off downloads into `music_dir`, driven by a prompt:

- **`-s`** asks for the type (1 track, 2 album, 3 playlist; ENTER = track), the search text, then
  shows the first 10 results: type a number, or press ENTER for the first one.
- **`-u`** asks for a URL. `watch?v=…` is a track (even with `&list=…`, as copied while a playlist
  plays), `playlist?list=OLAK5uy_…` and `browse/MPREb_…` are albums, any other `list=…` is a
  playlist. `youtube.com` and `youtu.be` links work too.

Files are named like the sync ones, with the same tags:

| What | Where | `.m3u8` |
|---|---|---|
| track, album | `Artist/Album/NN - Title.ext` | no |
| playlist | according to `mode`, like a synced playlist | yes |

For albums the script downloads the song version of each track (YouTube Music often lists the
music videos), keeping the album's track numbers.

These downloads are **not tracked by the sync**: `-p` never deletes them. A file already in
`music_dir` with the same name is reused instead of downloaded again. Things to know:

- a playlist listed in the config is refused: sync it with `-p`;
- a track reused from a synced playlist is still deleted by `-p` when it leaves that playlist;
- if a track downloaded with `-s`/`-u` later enters a synced playlist (for example a playlist
  first downloaded with `-u`, then added to the config), the sync reuses the file instead of
  downloading it again, and still never deletes it.

## Configuration

`ytm_utility.example.toml` documents every key. Relative paths are resolved against the config
folder, and `~` is expanded.

| Key | Default | |
|---|---|---|
| `auth_file` | `~/.config/ytm_utility/browser.json` | login file; if missing, no login |
| `music_dir` | — (required) | destination folder; use a dedicated one |
| `mode` | `"m3u8"` | file layout, see below |
| `playlists_subdir` | `"Playlists"` | where the `.m3u8` files go (`m3u8` mode only) |
| `delete_removed` | `true` | delete tracks that are no longer in any playlist |
| `lyrics` | `true` | embed lyrics when YouTube Music has them |
| `prefer_song_version` | `true` | for a music video, download the linked album version |
| `ytdlp_args` | `["--sleep-interval", "2", "--max-sleep-interval", "6"]` | extra yt-dlp arguments |
| `retry_passes` | `2` | how many times failed tracks are retried at the end of the run; `0` = never |
| `retry_delay` | `30` | seconds before the first retry, doubled before each next one |

Each tracked playlist is a `[[playlists]]` section:

```toml
[[playlists]]
id = "LM"              # "LM" = Liked; otherwise the ID or URL
name = "Liked"         # optional: .m3u8 and folder name (default: YouTube Music title)
reverse = false        # optional: true = oldest track first
```

Public playlists of other users work too.

## Layouts (`mode`)

**`m3u8`**: a single library. Each track is stored once, even if it is in several playlists;
the `.m3u8` files reference it with relative paths. Best for players that index by artist and
album and import `.m3u8` playlists.

```
music_dir/
├── Artist/Album/01 - Title.opus
└── Playlists/
    ├── Liked.m3u8
    └── Workout.m3u8
```

**`single_folder`**: one self-contained folder per playlist, easy to copy to a USB stick or a
phone. A track in several playlists appears in each folder as a hard link (no extra space,
no second download), or as a copy if the filesystem does not support hard links. Renaming a
playlist renames its folder.

```
music_dir/
├── Liked/
│   ├── Liked.m3u8
│   └── Artist - Title.opus
└── Workout/
    ├── Workout.m3u8
    └── Artist - Title.opus      ← same track as in Liked (hard link)
```

Changing `mode` on the same `music_dir` downloads everything again in the new layout, then
deletes the old files.

## Behavior

- **Incremental**: each track is downloaded once; the state is saved after every track, so an
  interrupted sync keeps the work already done.
- **Retries**: a track that fails does not stop the others. At the end of the run the failed
  tracks are retried, up to `retry_passes` times, after `retry_delay` seconds and then twice as
  long each time (30 s, then 60 s by default). This applies to `-p`, `-s` and `-u`. Tracks that
  still fail count as errors, and `-p` tries them again at the next sync. Ctrl-C during the wait
  stops the run without losing the tracks already downloaded.
- **Removed tracks** are deleted permanently (no trash). With `delete_removed = false` they stay
  on disk but leave the `.m3u8` files. Only files downloaded by the sync are ever deleted: a
  file already in `music_dir` with the same name (from `-s`/`-u`, or put there by hand) is reused
  instead of downloaded again, and is never deleted.
- **Safety**: if any playlist cannot be read (network, expired login), nothing is deleted in that
  sync. A playlist that suddenly returns no tracks is treated as an error, since it is usually an
  expired login. Use `-n` before big changes.
- **Files deleted by hand** are downloaded again; remove the track from the playlist instead.
- **Playlists removed from the config** are no longer synced, but nothing is deleted: their
  `.m3u8` and tracks stay on disk, like files downloaded with `-u`.
- **Unavailable tracks** are skipped and reported in the playlist summary.
- **One instance at a time**: a lock prevents two syncs on the same `music_dir`.

## Metadata

| Tag | Source |
|---|---|
| title, artists | track |
| album, album artist, track number / total, year | album page |
| cover | album cover at 1200×1200, cropped square; the thumbnail otherwise |
| lyrics | YouTube Music (`lyrics = true`) |
| comment | track URL on music.youtube.com |

`.opus` files use Vorbis comments (cover in `METADATA_BLOCK_PICTURE`), `.m4a` files standard MP4
tags.

**Music videos.** A playlist entry is often a music video, with no album and a title like
`Artist - Title (Official Video)`. With `prefer_song_version = true` the script uses the album
version YouTube Music links to it (the song/video switch in the app), or searches for it by title
and artist. A search result is accepted only with the same title, at least one shared artist and
a duration within 15 seconds; otherwise the video metadata are kept. If both the video and the
album version are in your playlists, only one file is saved.

## Files in `music_dir`

| File | |
|---|---|
| `.ytm_utility_state.json` | maps tracks to files; do not edit it |
| `.ytm_utility.lock` | lock of the running instance |
| `.ytm_utility_tmp_*` | temporary download folder, removed at the end |

Deleting the state file makes the script forget which files it owns: the next sync reuses the
files whose names still match, but treats them as not its own and never deletes them; files
that no longer match (renamed on YouTube Music, a different `mode`) are downloaded again and the
old ones must be cleaned up by hand.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `Auth file ... not found` | no login: run `./ytm_utility.py --auth` if you need Liked or private playlists |
| 401/403 errors on playlists, or "returned no tracks" | expired login: run `--auth` again |
| downloads failing with yt-dlp errors | update yt-dlp |
| sporadic `HTTP Error 403: Forbidden` on single tracks | YouTube rejected that stream URL; the retries usually fix it. If it happens often, update yt-dlp (nightly) and install a PO token provider plugin; run the failed command with `-v` instead of `-q` to see the details |
| `HTTP Error 429` | too many requests: raise the intervals in `ytdlp_args` and retry later |
| track with music video metadata | the album version does not exist or was not found with certainty |
| the sync reports fewer tracks than YouTube or YouTube Music show | the count in the YouTube and YouTube Music interfaces also includes tracks that are no longer available (deleted videos, for example), which YouTube never returns in the list, so it is not a reliable reference. The Liked playlist on YouTube also includes non-music videos, which YouTube Music does not show. Compare the actual entries instead: the `.m3u8` has one per track. If both a music video and its album version are liked, they share one file but have two entries |
| new tracks missing from a playlist in Jellyfin (or another media server), though they are in the `.m3u8` | the server has not re-read the `.m3u8`: scan the library, then refresh the playlist's metadata (in Jellyfin: *Refresh metadata* → *Replace all metadata*) |

yt-dlp also reads `~/.config/yt-dlp/config`, so any option set there (e.g. for the PO token)
applies to this script as well.
