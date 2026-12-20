#!/usr/bin/python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["ytmusicapi>=1.10", "mutagen>=1.47"]
# ///
"""
Scarica da YouTube Music file audio taggati in una cartella locale (music_dir nella config).
Tre modalità:

    -p, --playlist  sincronizza le playlist della config (compresi i "Mi piace")
    -s, --search    cerca un brano, un album o una playlist e lo scarica
    -u, --url       scarica il brano, l'album o la playlist di un URL

I download di -s e -u sono una tantum: non entrano nello stato della sync, che quindi non li
elimina mai; solo le playlist hanno un .m3u8. Se un brano già scaricato così entra in una
playlist sincronizzata, la sync riusa il file (stesso nome) invece di riscaricarlo, e
continua a non eliminarlo. Il resto di questo testo descrive la sync.

Sync: due organizzazioni (mode nella config):

    mode = "m3u8" (default)                       mode = "single_folder"
    music_dir/                                    music_dir/
    ├── Artista/Album/01 - Titolo.opus            ├── Mi piace/
    └── Playlists/                                │   ├── Mi piace.m3u8
        ├── Mi piace.m3u8                         │   └── Artista - Titolo.opus
        └── Palestra.m3u8                         └── Palestra/ ...

Tag completi, copertina e testo incorporati; i .m3u8 tengono l'ordine di YouTube Music.
In m3u8 un brano presente in più playlist è un file solo, in single_folder uno per cartella
(hard link). I brani che non sono più in nessuna playlist tracciata vengono eliminati
(delete_removed nella config).

Dipendenze Python: ytmusicapi (playlist e metadati) e mutagen (tag), Python 3.11+.
Servono gli eseguibili yt-dlp e ffmpeg nel PATH. L'audio è quello pubblicato da YouTube
(Opus o AAC) estratto senza ricompressione; ~/.config/yt-dlp/config viene letto come al solito.

Il login (file di header del browser) serve solo a ytmusicapi per leggere le playlist:
i download con yt-dlp sono anonimi, salvo argomenti diversi in ytdlp_args.
"""

import argparse
import base64
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

try:
    import ytmusicapi
    from mutagen.flac import Picture
    from mutagen.mp4 import MP4, MP4Cover
    from mutagen.oggopus import OggOpus
    from ytmusicapi.exceptions import YTMusicError
except ImportError as e:
    sys.exit(f"Missing Python module '{e.name}': pip install --user ytmusicapi mutagen "
             f"(or run it with: uv run {Path(__file__).name})")

SCRIPT_VERSION = "2.0"

# Colori solo su terminale: sotto cron l'output resta leggibile
if sys.stdout.isatty():
    RESET, RED, GREEN, YELLOW = "\033[0m", "\033[31m", "\033[32m", "\033[33m"
else:
    RESET = RED = GREEN = YELLOW = ""

DEFAULT_CONFIG = Path(__file__).resolve().parent / "ytm_utility.toml"  # accanto allo script
# fuori dalla cartella dello script (e quindi dalla repo): dà accesso all'account Google
DEFAULT_AUTH = Path("~/.config/ytm_utility/browser.json").expanduser()
LIKED_ID = "LM"  # playlist dei "Mi piace", solo con login
DEFAULT_PLAYLISTS_SUBDIR = "Playlists"
MODE_M3U8 = "m3u8"             # libreria Artista/Album unica + un .m3u8 per playlist
MODE_FOLDER = "single_folder"  # una cartella autonoma per playlist (brani in più playlist = più file)
MODES = (MODE_M3U8, MODE_FOLDER)
STATE_FILE = ".ytm_utility_state.json"
LOCK_FILE = ".ytm_utility.lock"
TMP_PREFIX = ".ytm_utility_tmp_"

WATCH_URL = "https://music.youtube.com/watch?v={}"
# -x senza --audio-format: estrae l'audio così com'è (webm/opus -> .opus, m4a -> .m4a)
YTDLP_DOWNLOAD_ARGS = ("-q", "--no-warnings", "--no-playlist", "-f", "bestaudio", "-x")
DEFAULT_YTDLP_ARGS = ("--sleep-interval", "2", "--max-sleep-interval", "6")
# brani falliti (spesso 403 sporadici): riprovati a fine giro, dopo retry_delay, retry_delay*2, ... secondi
DEFAULT_RETRY_PASSES = 2
DEFAULT_RETRY_DELAY = 30

SONG_VIDEO_TYPE = "MUSIC_VIDEO_TYPE_ATV"  # brano dell'album (canale "- Topic"), non videoclip
# parti del titolo che indicano il video e non il brano: "(Official Video)", "[4K]", "(Lyric Video)"...
VIDEO_TITLE_NOISE = re.compile(
    r"\s*[(\[][^)\]]*\b(official|video|videoclip|audio|lyrics?|visuali[sz]er|4k|hd|mv|m/v)\b[^)\]]*[)\]]", re.I)
SEARCH_RESULTS = 5
MAX_DURATION_DIFF = 15  # secondi: oltre è probabilmente un'altra versione (live, extended)
COVER_SIZE = 1200
GOOGLE_IMAGE_SIZE = re.compile(r"=w\d+-h\d+[^/]*$")  # suffisso dimensione delle immagini lh3.googleusercontent
SQUARE_CROP = "crop='min(iw,ih)':'min(iw,ih)'"       # copertine 16:9 dei videoclip -> quadrato centrale
HTTP_TIMEOUT = 30

PLAYLIST_ID_IN_URL = re.compile(r"[?&]list=([\w-]+)")
VIDEO_ID_IN_URL = re.compile(r"(?:[?&]v=|youtu\.be/)([\w-]{11})")
BROWSE_ID_IN_URL = re.compile(r"/browse/([\w-]+)")
YOUTUBE_HOSTS = ("youtube.com", "youtu.be")
ALBUM_BROWSE_PREFIX = "MPREb_"      # browseId degli album
ALBUM_PLAYLIST_PREFIX = "OLAK5uy_"  # playlist audio di un album: l'URL che YouTube Music dà per gli album
PLAYLIST_BROWSE_PREFIX = "VL"       # browseId delle playlist = "VL" + playlistId

# (tipo, filtro di ricerca di ytmusicapi), nell'ordine del prompt di -s
SEARCH_KINDS = (("song", "songs"), ("album", "albums"), ("playlist", "playlists"))
SEARCH_LIMIT = 10
PATH_SEPARATORS = re.compile(r"[/\\]")
INVALID_FILENAME_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
MAX_NAME_BYTES = 180  # margine sotto i 255 byte per nome dei filesystem comuni
UNKNOWN_ARTIST = "Unknown Artist"
UNKNOWN_ALBUM = "Unknown Album"

AUTH_HELP = """\
1. Open https://music.youtube.com in Firefox or Chrome, logged in with your account
2. Open the developer tools (F12) > Network tab, type "browse" in the filter
3. Click "Library" on the page: POST requests to "browse" appear (any of them works)
4. Copy its request headers
   Firefox: right click > Copy Value > Copy Request Headers
   Chrome:  click it > Headers > Request Headers, select everything and copy
5. Paste them below and press Enter on an empty line
The file grants access to your Google account: keep it private (it is saved with mode 600).
It stays valid until you log out of that browser session."""


# ---------------------------------------------------------------- output

def info(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(f"{YELLOW}{message}{RESET}", file=sys.stderr, flush=True)


def error(message: str) -> None:
    print(f"{RED}{message}{RESET}", file=sys.stderr, flush=True)


def short(exc: Exception, limit: int = 200) -> str:
    """
    Prima riga dell'errore, accorciata: ytmusicapi a volte include l'intera risposta JSON
    """
    text = next(iter(str(exc).splitlines()), "") or type(exc).__name__
    return text if len(text) <= limit else f"{text[:limit]}..."


# ---------------------------------------------------------------- config

@dataclass(frozen=True)
class PlaylistConfig:
    id: str
    name: str | None = None  # nome del file .m3u8 (e della cartella in single_folder), None = titolo su YTM
    reverse: bool = False    # True = dal brano più vecchio al più recente


@dataclass(frozen=True)
class Config:
    auth_file: Path
    music_dir: Path
    mode: str
    playlists_subdir: str  # solo in modalità m3u8
    delete_removed: bool
    lyrics: bool
    prefer_song_version: bool
    ytdlp_args: tuple[str, ...]
    retry_passes: int   # giri di nuovi tentativi sui brani falliti, 0 = nessuno
    retry_delay: float  # secondi prima del primo giro, raddoppiano a ogni giro
    playlists: tuple[PlaylistConfig, ...]


def expand(path: str | Path) -> Path:
    return Path(path).expanduser()


PATH_KEYS = ("auth_file", "music_dir")


def read_config(path: Path, required: bool) -> dict[str, Any]:
    """
    Legge il TOML; senza file ritorna {} se non è obbligatorio (comandi auth e playlists).
    I percorsi relativi valgono rispetto alla cartella della config, non alla directory
    corrente (sotto cron è un'altra)
    """
    if not path.is_file():
        if required:
            raise RuntimeError(f"Config file {path} not found "
                               f"(copy ytm_utility.example.toml to {DEFAULT_CONFIG.name} next to the script)")
        return {}
    with path.open("rb") as file:
        raw = tomllib.load(file)
    for key in PATH_KEYS:
        if isinstance(raw.get(key), str):
            raw[key] = str(path.resolve().parent / expand(raw[key]))  # un percorso assoluto resta com'è
    return raw


def auth_path(raw: dict[str, Any]) -> Path:
    return expand(raw.get("auth_file", DEFAULT_AUTH))


def playlist_id(value: Any) -> str:
    """
    Accetta l'ID o l'URL completo della playlist
    """
    text = str(value).strip()
    return m.group(1) if (m := PLAYLIST_ID_IN_URL.search(text)) else text


def parse_config(raw: dict[str, Any], need_playlists: bool = True) -> Config:
    """
    Valida la config, ValueError con un messaggio chiaro se qualcosa manca.
    Le sezioni [[playlists]] servono solo alla sync (-p), non a -s e -u
    """
    if not raw.get("music_dir"):
        raise ValueError("Config: 'music_dir' is required")
    entries = raw.get("playlists") or []
    if not isinstance(entries, list) or (need_playlists and not entries):
        raise ValueError("Config: add at least one [[playlists]] section")
    playlists = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("id"):
            raise ValueError("Config: every [[playlists]] section needs an 'id'")
        playlists.append(PlaylistConfig(playlist_id(entry["id"]), entry.get("name") or None,
                                        bool(entry.get("reverse", False))))
    ids = [p.id for p in playlists]
    if len(ids) != len(set(ids)):
        raise ValueError("Config: the same playlist id is listed twice")
    args = raw.get("ytdlp_args", DEFAULT_YTDLP_ARGS)
    if not isinstance(args, (list, tuple)):
        raise ValueError("Config: 'ytdlp_args' must be a list of strings")
    mode = raw.get("mode", MODE_M3U8)
    if mode not in MODES:
        raise ValueError(f"Config: 'mode' must be one of {', '.join(MODES)}")
    retry_passes = raw.get("retry_passes", DEFAULT_RETRY_PASSES)
    if isinstance(retry_passes, bool) or not isinstance(retry_passes, int) or retry_passes < 0:
        raise ValueError("Config: 'retry_passes' must be an integer >= 0")
    retry_delay = raw.get("retry_delay", DEFAULT_RETRY_DELAY)
    if isinstance(retry_delay, bool) or not isinstance(retry_delay, (int, float)) or retry_delay < 0:
        raise ValueError("Config: 'retry_delay' must be a number of seconds >= 0")
    return Config(
        auth_file=auth_path(raw),
        music_dir=expand(raw["music_dir"]),
        mode=mode,
        playlists_subdir=clean_name(str(raw.get("playlists_subdir", DEFAULT_PLAYLISTS_SUBDIR)), DEFAULT_PLAYLISTS_SUBDIR),
        delete_removed=bool(raw.get("delete_removed", True)),
        lyrics=bool(raw.get("lyrics", True)),
        prefer_song_version=bool(raw.get("prefer_song_version", True)),
        ytdlp_args=tuple(str(a) for a in args),
        retry_passes=retry_passes,
        retry_delay=float(retry_delay),
        playlists=tuple(playlists),
    )


# ---------------------------------------------------------------- stato e file

@dataclass
class State:
    """
    Cosa ha scaricato lo script: solo questi file vengono gestiti (e quindi eliminati)
    """
    # chiave (track_key) -> percorso relativo a music_dir
    tracks: dict[str, str] = field(default_factory=dict)
    # playlistId -> {"file": .m3u8 relativo a music_dir, "dir": cartella in single_folder, "count": brani}
    playlists: dict[str, dict[str, Any]] = field(default_factory=dict)
    # file di tracks che erano già su disco (scaricati con -s/-u o messi a mano) e che la sync
    # ha riusato invece di riscaricarli: non li ha scaricati lei, quindi non li elimina mai
    external: set[str] = field(default_factory=set)


def load_state(music_dir: Path) -> State:
    path = music_dir / STATE_FILE
    if not path.exists():
        return State()
    data = json.loads(path.read_text(encoding="utf-8"))
    return State(dict(data.get("tracks", {})), dict(data.get("playlists", {})), set(data.get("external", [])))


def write_atomic(path: Path, text: str) -> None:
    """
    Scrive su un file temporaneo e lo rinomina: un'interruzione non lascia file a metà
    """
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def save_state(music_dir: Path, state: State) -> None:
    data = {"version": 1, "tracks": state.tracks, "playlists": state.playlists, "external": sorted(state.external)}
    write_atomic(music_dir / STATE_FILE, json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True))


@contextmanager
def single_instance(music_dir: Path) -> Generator[None, None, None]:
    """
    Impedisce due sync contemporanee sulla stessa cartella (es. cron che si sovrappone)
    """
    with (music_dir / LOCK_FILE).open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"Another sync is already running on {music_dir}") from None
        yield


@contextmanager
def temp_dir(music_dir: Path) -> Generator[Path, None, None]:
    """
    Cartella temporanea dentro music_dir (stesso filesystem: i file si spostano con replace).
    Toglie anche quelle rimaste da esecuzioni interrotte: col lock nessun altro le sta usando
    """
    for stale in music_dir.glob(f"{TMP_PREFIX}*"):
        shutil.rmtree(stale, ignore_errors=True)
    with tempfile.TemporaryDirectory(prefix=TMP_PREFIX, dir=music_dir, ignore_cleanup_errors=True) as tmp:
        yield Path(tmp)


def clean_name(text: str, fallback: str) -> str:
    """
    Nome di file/cartella valido: niente separatori o caratteri vietati, niente punto iniziale
    (file nascosto), lunghezza entro MAX_NAME_BYTES
    """
    name = INVALID_FILENAME_CHARS.sub("", PATH_SEPARATORS.sub("-", text)).strip(" .")
    while len(name.encode()) > MAX_NAME_BYTES:
        name = name[:-1]
    return name.rstrip(" .") or fallback


def prune_empty_dirs(directory: Path, root: Path) -> None:
    """
    Rimuove le cartelle rimaste vuote risalendo fino a root (esclusa)
    """
    while directory != root and directory.is_relative_to(root):
        try:
            directory.rmdir()
        except OSError:
            return
        directory = directory.parent


# ---------------------------------------------------------------- processi

def run(cmd: Sequence[str]) -> int:
    """
    Esegue il comando senza shell e ne ritorna l'exit code (stampato solo se fallisce)
    """
    try:
        code = subprocess.run(cmd).returncode
    except FileNotFoundError:
        error(f"{cmd[0]} is not installed or not in PATH")
        return 127
    if code:
        error(f"Command failed with return code {code}: {shlex.join(cmd)}")
    return code


def ytdlp_template(directory: Path, template: str) -> str:
    """
    Template -o dentro directory: i '%' del percorso vanno raddoppiati per yt-dlp
    """
    return str(Path(str(directory).replace("%", "%%")) / template)


def download_audio(video_id: str, directory: Path, extra_args: Sequence[str]) -> Path:
    """
    Scarica l'audio del video in directory e ritorna il file
    """
    cmd = ["yt-dlp", *YTDLP_DOWNLOAD_ARGS, *extra_args,
           "-o", ytdlp_template(directory, "%(id)s.%(ext)s"), "--", WATCH_URL.format(video_id)]
    if run(cmd) != 0:
        raise RuntimeError("yt-dlp failed")
    files = [f for f in directory.iterdir() if f.stem == video_id and f.suffix in TAGGERS]
    if not files:
        found = ", ".join(f.name for f in directory.iterdir()) or "nothing"
        raise RuntimeError(f"no supported audio file downloaded (found: {found})")
    return files[0]


T = TypeVar("T")


def process_with_retries(todo: Sequence[T], label: Callable[[T], str], attempt: Callable[[T], None],
                         config: Config) -> int:
    """
    Esegue attempt su ogni elemento; quelli falliti (spesso 403 sporadici di YouTube, che yt-dlp
    non ritenta da solo) vengono riprovati a fine giro, fino a retry_passes volte, aspettando
    retry_delay secondi prima del primo giro e il doppio a ogni giro successivo.
    Un elemento che fallisce non ferma gli altri. Ritorna quanti falliscono ancora alla fine
    """
    pending = list(todo)
    for attempt_pass in range(config.retry_passes + 1):
        if attempt_pass:
            delay = config.retry_delay * 2 ** (attempt_pass - 1)
            warn(f"Retry {attempt_pass}/{config.retry_passes}: {len(pending)} failed, waiting {delay:g}s")
            time.sleep(delay)
        failed = []
        for number, item in enumerate(pending, start=1):
            info(f"[{number}/{len(pending)}] {label(item)}")
            try:
                attempt(item)
            except Exception as e:
                error(f"  failed: {short(e)}")
                failed.append(item)
        pending = failed
        if not pending:
            break
    return len(pending)


def fetch_cover(url: str, directory: Path) -> bytes | None:
    """
    Scarica la copertina e la converte in JPEG quadrato con ffmpeg (None se fallisce)
    """
    source, cover = directory / "cover.src", directory / "cover.jpg"
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as response:
            source.write_bytes(response.read())
    except (OSError, ValueError) as e:
        warn(f"  cover download failed: {short(e)}")
        return None
    if run(["ffmpeg", "-v", "error", "-y", "-i", str(source), "-vf", SQUARE_CROP,
            "-frames:v", "1", "-q:v", "2", str(cover)]) != 0:
        return None
    return cover.read_bytes()


# ---------------------------------------------------------------- metadati

@dataclass
class TrackInfo:
    source_id: str  # videoId scaricato: la versione "brano" se il like era su un videoclip
    title: str
    artists: list[str]
    album: str
    album_artists: list[str]
    track_number: int | None = None
    track_total: int | None = None
    year: str | None = None
    cover_url: str | None = None
    lyrics: str | None = None

    @property
    def url(self) -> str:
        return WATCH_URL.format(self.source_id)


def artist_names(artists: list[dict[str, Any]] | None) -> list[str]:
    return [a["name"] for a in artists or [] if a.get("name")]


def largest_thumbnail(thumbnails: list[dict[str, Any]] | None) -> str | None:
    """
    URL della miniatura più grande; per le immagini di Google chiede direttamente COVER_SIZE
    """
    if not thumbnails:
        return None
    url = max(thumbnails, key=lambda t: t.get("width") or 0)["url"]
    return GOOGLE_IMAGE_SIZE.sub(f"=w{COVER_SIZE}-h{COVER_SIZE}-l90-rj", url)


def same_title(a: str | None, b: str | None) -> bool:
    return bool(a and b) and a.casefold().strip() == b.casefold().strip()


def song_title(title: str, artists: list[str]) -> str:
    """
    Titolo di un videoclip ridotto a quello del brano, per il confronto:
    toglie "(Official Video)" & co. e un eventuale "Artista - " iniziale
    """
    text = " ".join(VIDEO_TITLE_NOISE.sub("", title).split()).casefold()
    for artist in artists:
        prefix = f"{artist.casefold()} - "
        if text.startswith(prefix):
            return text.removeprefix(prefix)
    return text


class Metadata:
    """
    Raccoglie i metadati da YouTube Music, con cache degli album (più brani dello stesso album
    = una sola richiesta)
    """

    def __init__(self, yt: ytmusicapi.YTMusic, lyrics: bool, prefer_song_version: bool) -> None:
        self.yt = yt
        self.lyrics = lyrics
        self.prefer_song_version = prefer_song_version
        self.albums: dict[str, dict[str, Any] | None] = {}

    def album(self, browse_id: str) -> dict[str, Any] | None:
        if browse_id not in self.albums:
            try:
                self.albums[browse_id] = self.yt.get_album(browse_id)
            except Exception as e:  # metadati ridotti, ma il brano si scarica lo stesso
                warn(f"  album {browse_id} unavailable: {short(e)}")
                self.albums[browse_id] = None
        return self.albums[browse_id]

    def watch(self, video_id: str) -> tuple[dict[str, Any] | None, str | None]:
        """
        (versione "brano" collegata al video se esiste, id del testo).
        YouTube Music accoppia videoclip e brano dell'album (selettore brano/video dell'app)
        """
        try:
            data = self.yt.get_watch_playlist(videoId=video_id, limit=1)
        except Exception as e:
            warn(f"  watch data unavailable: {short(e)}")
            return None, None
        tracks = data.get("tracks") or []
        pair = [t for t in (tracks[0], tracks[0].get("counterpart")) if t] if tracks else []
        # per un video non più disponibile YouTube Music risponde con un altro brano:
        # né la versione album né il testo valgono se la coppia non contiene il nostro video
        if video_id not in {t.get("videoId") for t in pair}:
            return None, None
        song = next((t for t in pair if t.get("videoType") == SONG_VIDEO_TYPE and t.get("album")), None)
        return song, data.get("lyrics")

    def search_song(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """
        Versione "brano" di un videoclip cercata per titolo e artisti, quando YouTube Music non
        la collega. Accetta solo un risultato con lo stesso titolo, almeno un artista in comune
        e durata simile: meglio i metadati del video che quelli di un brano sbagliato
        """
        artists = artist_names(item.get("artists"))
        title = song_title(item.get("title") or "", artists)
        if not title or not artists:
            return None
        try:
            results = self.yt.search(f"{' '.join(artists)} {title}", filter="songs", limit=SEARCH_RESULTS)
        except Exception as e:
            warn(f"  song search failed: {short(e)}")
            return None
        wanted_artists = {a.casefold() for a in artists}
        duration = item.get("duration_seconds")
        for result in results[:SEARCH_RESULTS]:
            if not (result.get("videoId") and result.get("album")):
                continue
            if song_title(result.get("title") or "", artists) != title:
                continue
            if not wanted_artists & {a.casefold() for a in artist_names(result.get("artists"))}:
                continue
            other = result.get("duration_seconds")
            if duration and other and abs(duration - other) > MAX_DURATION_DIFF:
                continue
            return result
        return None

    def fetch_lyrics(self, browse_id: str) -> str | None:
        try:
            result = self.yt.get_lyrics(browse_id)
        except Exception:
            return None
        text = result.get("lyrics") if result else None
        return text if isinstance(text, str) and text.strip() else None

    def track_info(self, item: dict[str, Any]) -> TrackInfo:
        """
        Metadati di un brano della playlist, arricchiti con i dati dell'album
        """
        source, lyrics_id = item, None
        wants_song = self.prefer_song_version and not item.get("album")
        if self.lyrics or wants_song:
            song, lyrics_id = self.watch(item["videoId"])
            if wants_song and (song := song or self.search_song(item)):
                source = song
                if self.lyrics and not lyrics_id:
                    lyrics_id = self.watch(song["videoId"])[1]

        artists = artist_names(source.get("artists")) or artist_names(item.get("artists")) or [UNKNOWN_ARTIST]
        title = source.get("title") or item.get("title") or source["videoId"]
        album_ref = source.get("album") or {}
        album = self.album(album_ref["id"]) if album_ref.get("id") else None

        track = TrackInfo(source_id=source["videoId"], title=title, artists=artists,
                          album=album_ref.get("name") or title, album_artists=artists[:1], year=source.get("year"))
        if album:
            tracks = album.get("tracks") or []
            match = next((t for t in tracks if t.get("videoId") == track.source_id), None) \
                or next((t for t in tracks if same_title(t.get("title"), title)), None)
            track.album = album.get("title") or track.album
            track.album_artists = artist_names(album.get("artists")) or track.album_artists
            track.track_number = match.get("trackNumber") if match else None
            track.track_total = album.get("trackCount") or len(tracks) or None
            track.year = album.get("year") or track.year
            track.cover_url = largest_thumbnail(album.get("thumbnails"))
        track.cover_url = track.cover_url or largest_thumbnail(
            source.get("thumbnails") or source.get("thumbnail") or item.get("thumbnails"))
        if self.lyrics and lyrics_id:
            track.lyrics = self.fetch_lyrics(lyrics_id)
        return track


def library_path(track: TrackInfo, suffix: str) -> Path:
    """
    Artista dell'album/Album/NN - Titolo.ext, relativo a music_dir
    """
    stem = clean_name(track.title, track.source_id)
    if track.track_number:
        stem = f"{track.track_number:02d} - {stem}"
    return Path(clean_name(track.album_artists[0], UNKNOWN_ARTIST), clean_name(track.album, UNKNOWN_ALBUM),
                f"{stem}{suffix}")


# ---------------------------------------------------------------- tag

def vorbis_tags(track: TrackInfo) -> dict[str, list[str]]:
    tags = {
        "TITLE": [track.title],
        "ARTIST": track.artists,
        "ALBUM": [track.album],
        "ALBUMARTIST": track.album_artists,
        "TRACKNUMBER": [str(track.track_number)] if track.track_number else [],
        "TRACKTOTAL": [str(track.track_total)] if track.track_number and track.track_total else [],
        "DATE": [track.year] if track.year else [],
        "LYRICS": [track.lyrics] if track.lyrics else [],
        "COMMENT": [track.url],
    }
    return {key: values for key, values in tags.items() if values}


def tag_opus(path: Path, track: TrackInfo, cover: bytes | None) -> None:
    audio = OggOpus(path)
    audio.tags.clear()
    for key, values in vorbis_tags(track).items():
        audio[key] = values
    if cover:
        picture = Picture()
        picture.type = 3  # front cover
        picture.mime = "image/jpeg"
        picture.desc = "Cover"
        picture.data = cover
        audio["METADATA_BLOCK_PICTURE"] = [base64.b64encode(picture.write()).decode("ascii")]
    audio.save()


def tag_m4a(path: Path, track: TrackInfo, cover: bytes | None) -> None:
    audio = MP4(path)
    if audio.tags is None:
        audio.add_tags()
    audio.tags.clear()
    tags: dict[str, list[Any]] = {
        "\xa9nam": [track.title],
        "\xa9ART": track.artists,
        "\xa9alb": [track.album],
        "aART": track.album_artists,
        "trkn": [(track.track_number, track.track_total or 0)] if track.track_number else [],
        "\xa9day": [track.year] if track.year else [],
        "\xa9lyr": [track.lyrics] if track.lyrics else [],
        "\xa9cmt": [track.url],
        "covr": [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)] if cover else [],
    }
    for key, values in tags.items():
        if values:
            audio.tags[key] = values
    audio.save()


# formati che yt-dlp produce con -x da "bestaudio" -> funzione che scrive i tag
TAGGERS: dict[str, Callable[[Path, TrackInfo, bytes | None], None]] = {".opus": tag_opus, ".m4a": tag_m4a}


# ---------------------------------------------------------------- sync

@dataclass
class FetchedPlaylist:
    config: PlaylistConfig
    title: str
    tracks: list[dict[str, Any]]  # solo brani disponibili, nell'ordine della config
    name: str = ""                # nome del .m3u8 e della cartella, unico tra le playlist


# chiave dello stato -> (brano, playlist da cui arriva)
Wanted = dict[str, tuple[dict[str, Any], FetchedPlaylist]]


def open_ytmusic(auth_file: Path, anonymous_ok: bool = False, notify: bool = True) -> ytmusicapi.YTMusic:
    """
    Sessione con login se il file esiste; senza, anonima (se ammessa): si leggono solo
    le playlist pubbliche e non in elenco. notify=False: niente avviso (ricerca e URL)
    """
    if auth_file.is_file():
        return ytmusicapi.YTMusic(str(auth_file))
    if not anonymous_ok:
        raise RuntimeError(f"Auth file {auth_file} not found: create it with 'ytm_utility.py --auth'")
    if notify:
        warn(f"Auth file {auth_file} not found: no login, only public and unlisted playlists can be read")
    return ytmusicapi.YTMusic()


def fetch_playlists(yt: ytmusicapi.YTMusic, config: Config, state: State,
                    logged_in: bool) -> tuple[list[FetchedPlaylist], list[str]]:
    """
    Scarica l'elenco brani di ogni playlist; ritorna (playlist lette, id di quelle fallite).
    Senza login i "Mi piace" e le playlist private falliscono, le altre si sincronizzano lo stesso
    """
    fetched, failed = [], []
    for cfg in config.playlists:
        if cfg.id == LIKED_ID and not logged_in:
            error(f"Playlist {LIKED_ID} (Liked): needs the login, create it with 'ytm_utility.py --auth'")
            failed.append(cfg.id)
            continue
        try:
            data = yt.get_playlist(cfg.id, limit=None)
        except KeyError:  # ytmusicapi non trova il contenuto: playlist inesistente o non visibile
            hint = "private? it needs the login" if not logged_in else "deleted, or not visible to this account?"
            error(f"Playlist {cfg.id}: not found ({hint}). Check the ID with 'ytm_utility.py --list'")
            failed.append(cfg.id)
            continue
        except Exception as e:
            error(f"Playlist {cfg.id}: {short(e)}")
            failed.append(cfg.id)
            continue
        items = [t for t in data.get("tracks") or [] if t]
        tracks = [t for t in items if t.get("videoId") and t.get("isAvailable", True)]
        title = data.get("title") or cfg.id
        previous = state.playlists.get(cfg.id, {}).get("count", 0)
        if not tracks and previous:
            # una playlist che si svuota di colpo è più spesso un login scaduto che una scelta
            error(f"Playlist {title} ({cfg.id}) returned no tracks (it had {previous}): expired login? "
                  "If you emptied it on purpose, remove it from the config")
            failed.append(cfg.id)
            continue
        if cfg.reverse:
            tracks.reverse()
        unavailable = f", {len(items) - len(tracks)} unavailable skipped" if len(items) > len(tracks) else ""
        info(f"Playlist {title}: {len(tracks)} tracks{unavailable}")
        fetched.append(FetchedPlaylist(cfg, title, tracks))

    used_names: set[str] = set()
    for playlist in fetched:
        name = clean_name(playlist.config.name or playlist.title, playlist.config.id)
        if name.casefold() in used_names:
            name = f"{name} ({playlist.config.id})"
        used_names.add(name.casefold())
        playlist.name = name
    return fetched, failed


def track_key(config: Config, playlist_id: str, video_id: str) -> str:
    """
    Chiave nello stato: in m3u8 un brano è unico in libreria, in single_folder ogni playlist
    ha la sua copia (gli ID di YouTube non contengono '/')
    """
    return f"{playlist_id}/{video_id}" if config.mode == MODE_FOLDER else video_id


def wanted_tracks(config: Config, fetched: list[FetchedPlaylist]) -> Wanted:
    return {track_key(config, playlist.config.id, item["videoId"]): (item, playlist)
            for playlist in fetched for item in playlist.tracks}


def track_path(config: Config, track: TrackInfo, playlist: FetchedPlaylist, suffix: str) -> Path:
    """
    Percorso relativo a music_dir: Artista/Album/NN - Titolo.ext oppure Playlist/Artista - Titolo.ext
    """
    if config.mode == MODE_FOLDER:
        return Path(playlist.name, f"{clean_name(f'{track.artists[0]} - {track.title}', track.source_id)}{suffix}")
    return library_path(track, suffix)


def playlist_file(config: Config, playlist: FetchedPlaylist) -> Path:
    """
    Percorso del .m3u8 relativo a music_dir: in Playlists/ oppure dentro la cartella della playlist
    """
    folder = playlist.name if config.mode == MODE_FOLDER else config.playlists_subdir
    return Path(folder, f"{playlist.name}.m3u8")


def link_or_copy(source: Path, target: Path) -> None:
    """
    Hard link (stesso file su disco, nessuno spazio in più), copia se il filesystem non lo permette
    """
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)


def remove_file(config: Config, rel: str) -> None:
    path = config.music_dir / rel
    path.unlink(missing_ok=True)
    prune_empty_dirs(path.parent, config.music_dir)


def forget_missing_files(config: Config, state: State) -> None:
    """
    File cancellati a mano: escono dallo stato e vengono riscaricati se ancora in playlist
    """
    for key, rel in list(state.tracks.items()):
        if not (config.music_dir / rel).is_file():
            warn(f"Missing file, will be downloaded again if still wanted: {rel}")
            del state.tracks[key]
    state.external &= set(state.tracks.values())


def rename_folders(config: Config, state: State, fetched: list[FetchedPlaylist], dry_run: bool) -> None:
    """
    single_folder: se una playlist cambia nome (su YouTube Music o nella config) la sua
    cartella viene rinominata invece di riscaricare tutto
    """
    for playlist in fetched:
        entry = state.playlists.get(playlist.config.id, {})
        old = entry.get("dir")
        if not old or old == playlist.name:
            continue
        source, target = config.music_dir / old, config.music_dir / playlist.name
        if not source.is_dir() or target.exists():
            warn(f"Cannot rename folder {old} to {playlist.name} (missing source or target already exists)")
            continue
        info(f"{'Would rename' if dry_run else 'Renaming'} folder {old} -> {playlist.name}")
        if dry_run:
            continue
        source.rename(target)
        prefix, key_prefix = f"{old}/", f"{playlist.config.id}/"
        for key, rel in state.tracks.items():
            if key.startswith(key_prefix) and rel.startswith(prefix):
                state.tracks[key] = f"{playlist.name}/{rel.removeprefix(prefix)}"
        state.external = {f"{playlist.name}/{rel.removeprefix(prefix)}" if rel.startswith(prefix) else rel
                          for rel in state.external}
        if entry.get("file", "").startswith(prefix):
            entry["file"] = f"{playlist.name}/{entry['file'].removeprefix(prefix)}"
        entry["dir"] = playlist.name
        save_state(config.music_dir, state)


def copy_from_other_playlist(config: Config, state: State, video_id: str, playlist: FetchedPlaylist,
                             owners: dict[str, str]) -> str | None:
    """
    single_folder: il brano è già stato scaricato per un'altra playlist -> stesso file nella
    cartella di questa, senza scaricarlo di nuovo
    """
    if config.mode != MODE_FOLDER:
        return None
    for key, rel in state.tracks.items():
        if "/" not in key or key.split("/", 1)[1] != video_id:
            continue
        rel_new = Path(playlist.name, Path(rel).name)
        if existing := owners.get(rel_new.with_suffix("").as_posix()):
            return existing
        target = config.music_dir / rel_new
        if target.exists():  # file non gestito dallo script: lo scarica con un altro nome
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        link_or_copy(config.music_dir / rel, target)
        owners[rel_new.with_suffix("").as_posix()] = rel_new.as_posix()
        info(f"  copied from {rel}")
        return rel_new.as_posix()
    return None


def existing_file(config: Config, stem: Path) -> str | None:
    """
    File già presente in music_dir con questo percorso senza estensione, in un formato supportato
    """
    for suffix in TAGGERS:
        rel = stem.with_name(f"{stem.name}{suffix}")
        if (config.music_dir / rel).is_file():
            return rel.as_posix()
    return None


def add_track(item: dict[str, Any], playlist: FetchedPlaylist, metadata: Metadata, config: Config, state: State,
              tmp: Path, owners: dict[str, str]) -> tuple[str, bool]:
    """
    Metadati, download, copertina e tag di un brano; ritorna (percorso relativo a music_dir,
    True se è stato scaricato, False se il file c'era già).
    owners: percorso senza estensione -> percorso dei file già presenti (per non duplicarli)
    """
    if copied := copy_from_other_playlist(config, state, item["videoId"], playlist, owners):
        return copied, False
    track = metadata.track_info(item)
    if track.source_id != item["videoId"]:
        info(f"  using the album version {track.source_id}")
    # lo stesso brano è già presente tramite un altro videoId (es. videoclip e versione album)
    stem = track_path(config, track, playlist, "")
    if existing := owners.get(stem.as_posix()):
        info(f"  already on disk, reused: {existing}")
        return existing, False
    # già su disco ma non nello stato (scaricato con -s/-u): lo riusa senza riscaricarlo
    if existing := existing_file(config, stem):
        info(f"  already on disk (from -s/-u), reused: {existing}")
        state.external.add(existing)
        owners[stem.as_posix()] = existing
        return existing, False
    rel = save_track(track, stem, config, tmp)
    owners[rel.with_suffix("").as_posix()] = rel.as_posix()
    return rel.as_posix(), True


def save_track(track: TrackInfo, stem: Path, config: Config, tmp: Path) -> Path:
    """
    Download, copertina e tag; sposta il file in music_dir/stem.ext e ritorna il percorso
    relativo a music_dir (stem senza estensione: dipende dal formato scaricato)
    """
    work = tmp / track.source_id
    work.mkdir()
    try:
        audio = download_audio(track.source_id, work, config.ytdlp_args)
        cover = fetch_cover(track.cover_url, work) if track.cover_url else None
        TAGGERS[audio.suffix](audio, track, cover)
        rel = stem.with_name(f"{stem.name}{audio.suffix}")
        if (config.music_dir / rel).exists():  # file con lo stesso nome non gestito dallo script: non lo tocca
            rel = stem.with_name(f"{stem.name} [{track.source_id}]{audio.suffix}")
        target = config.music_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        audio.replace(target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return rel


def download_new(yt: ytmusicapi.YTMusic, config: Config, state: State, wanted: Wanted,
                 dry_run: bool) -> tuple[int, int, int]:
    """
    Aggiunge i brani non ancora nello stato: li scarica, o riusa il file se è già su disco;
    ritorna (scaricati, riusati, errori).
    Lo stato si salva dopo ogni brano: un'interruzione non fa perdere il lavoro fatto
    """
    todo = [(key, item, playlist) for key, (item, playlist) in wanted.items() if key not in state.tracks]
    if not todo:
        info("No new tracks")
        return 0, 0, 0
    info(f"{len(todo)} tracks to add (downloaded, or reused if already on disk)"
         f"{' (dry run, nothing is downloaded)' if dry_run else ''}")

    def label(entry: tuple[str, dict[str, Any], FetchedPlaylist]) -> str:
        _, item, playlist = entry
        folder = f" -> {playlist.name}" if config.mode == MODE_FOLDER else ""
        return f"{', '.join(artist_names(item.get('artists')))} - {item.get('title')}{folder}"

    if dry_run:
        for number, entry in enumerate(todo, start=1):
            info(f"[{number}/{len(todo)}] {label(entry)}")
        return 0, 0, 0

    metadata = Metadata(yt, config.lyrics, config.prefer_song_version)
    owners = {Path(rel).with_suffix("").as_posix(): rel for rel in state.tracks.values()}
    downloaded = reused = 0
    with temp_dir(config.music_dir) as tmp:
        def attempt(entry: tuple[str, dict[str, Any], FetchedPlaylist]) -> None:
            nonlocal downloaded, reused
            key, item, playlist = entry
            state.tracks[key], is_new = add_track(item, playlist, metadata, config, state, tmp, owners)
            save_state(config.music_dir, state)
            if is_new:
                downloaded += 1
            else:
                reused += 1

        # quelli che falliscono anche dopo i nuovi tentativi si riprovano alla prossima sync
        errors = process_with_retries(todo, label, attempt, config)
    return downloaded, reused, errors


def m3u8_text(playlist: FetchedPlaylist, files: dict[str, str], music_dir: Path, path: Path) -> str:
    """
    Contenuto del .m3u8 in path, nell'ordine della playlist. files: videoId -> percorso relativo
    a music_dir; i brani senza file (download fallito o dry run) vengono saltati
    """
    lines = ["#EXTM3U", f"#PLAYLIST:{playlist.name}"]
    for item in playlist.tracks:
        if (rel := files.get(item["videoId"])) is None:
            continue
        seconds = item.get("duration_seconds") or -1
        lines.append(f"#EXTINF:{seconds},{', '.join(artist_names(item.get('artists')))} - {item.get('title')}")
        lines.append(Path(os.path.relpath(music_dir / rel, path.parent)).as_posix())
    return "\n".join(lines) + "\n"


def write_playlists(config: Config, state: State, fetched: list[FetchedPlaylist], dry_run: bool) -> None:
    """
    Un .m3u8 per playlist con percorsi relativi, nell'ordine di YouTube Music.
    Toglie i .m3u8 spostati/rinominati; quelli di playlist non più nella config restano
    """
    for playlist in fetched:
        pid = playlist.config.id
        rel_file = playlist_file(config, playlist)
        path = config.music_dir / rel_file
        files = {item["videoId"]: rel for item in playlist.tracks
                 if (rel := state.tracks.get(track_key(config, pid, item["videoId"]))) is not None}
        if dry_run:
            present = sum(item["videoId"] in files for item in playlist.tracks)
            info(f"Would write {rel_file} ({present} of {len(playlist.tracks)} tracks already present)")
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, m3u8_text(playlist, files, config.music_dir, path))
        old = state.playlists.get(pid, {}).get("file")
        if old and old != rel_file.as_posix():
            remove_file(config, old)
        state.playlists[pid] = {"file": rel_file.as_posix(), "count": len(playlist.tracks)}
        if config.mode == MODE_FOLDER:
            state.playlists[pid]["dir"] = playlist.name

    configured = {p.id for p in config.playlists}
    for pid in [pid for pid in state.playlists if pid not in configured]:
        detach_playlist(config, state, pid, dry_run)


def detach_playlist(config: Config, state: State, pid: str, dry_run: bool) -> None:
    """
    Playlist tolta dalla config: smette di essere sincronizzata ma resta su disco, .m3u8 e brani.
    I suoi brani diventano external (come quelli di -u), così delete_removed non li elimina.
    Lo stato si modifica anche in dry run (non viene salvato) perché delete_removed lo veda
    """
    rel_file = state.playlists.pop(pid).get("file")
    info(f"{'Would stop' if dry_run else 'Stopped'} syncing {rel_file or pid} (no longer in the config): "
         f"its files stay on disk")
    kept = {rel for key, rel in state.tracks.items() if key.startswith(f"{pid}/")}  # single_folder
    if rel_file and (path := config.music_dir / rel_file).is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#"):
                kept.add(Path(os.path.relpath(path.parent / line, config.music_dir)).as_posix())
    state.external |= kept & set(state.tracks.values())


def delete_removed(config: Config, state: State, wanted: Wanted, dry_run: bool) -> int:
    """
    Elimina i file che non servono più a nessuna playlist tracciata; ritorna quanti.
    Quelli riusati da -s/-u (external) escono solo dallo stato: restano su disco
    """
    removed = 0
    for key in [k for k in state.tracks if k not in wanted]:
        rel = state.tracks.pop(key)
        if rel in state.tracks.values():
            continue  # stesso file usato da un'altra chiave ancora in playlist
        if rel in state.external:
            if not dry_run:
                state.external.discard(rel)
            continue
        info(f"{'Would remove' if dry_run else 'Removing'} {rel}")
        removed += 1
        if not dry_run:
            remove_file(config, rel)
    return removed


def sync(config: Config, dry_run: bool) -> int:
    """
    Playlist -> download dei brani nuovi -> .m3u8 -> eliminazione dei brani rimossi.
    Se una playlist non si legge l'eliminazione viene saltata: meglio un file in più che uno perso.
    Cambiando mode i file della modalità precedente vengono eliminati dopo aver scaricato i nuovi
    """
    logged_in = config.auth_file.is_file()
    yt = open_ytmusic(config.auth_file, anonymous_ok=True)
    config.music_dir.mkdir(parents=True, exist_ok=True)
    with single_instance(config.music_dir):
        state = load_state(config.music_dir)
        fetched, failed = fetch_playlists(yt, config, state, logged_in)
        wanted = wanted_tracks(config, fetched)
        forget_missing_files(config, state)
        if config.mode == MODE_FOLDER:
            rename_folders(config, state, fetched, dry_run)
        downloaded, reused, errors = download_new(yt, config, state, wanted, dry_run)
        write_playlists(config, state, fetched, dry_run)
        removed = 0
        if failed:
            warn(f"Deletion skipped: {len(failed)} playlist(s) could not be read")
        elif config.delete_removed:
            removed = delete_removed(config, state, wanted, dry_run)
        if not dry_run:
            save_state(config.music_dir, state)

    color = GREEN if not (failed or errors) else RED
    info(f"{color}Done: {downloaded} downloaded, {reused} already on disk, {removed} removed, {errors} errors, "
         f"{len(failed)} playlists failed{' (dry run)' if dry_run else ''}{RESET}")
    return 1 if failed or errors else 0


# ---------------------------------------------------------------- download singoli (-s, -u)

@dataclass(frozen=True)
class Target:
    """
    Cosa scaricare con -s o -u. item: il risultato di ricerca del brano, se c'è (evita una richiesta)
    """
    kind: str  # "song" (id = videoId), "album" (browseId) o "playlist" (playlistId)
    id: str
    item: dict[str, Any] | None = None


def ask(prompt: str, required: bool = False) -> str:
    """
    Riga letta dal terminale (required: ripete la domanda finché è vuota); Ctrl-D equivale a Ctrl-C
    """
    try:
        while not (answer := input(prompt).strip()) and required:
            pass
    except EOFError:
        raise KeyboardInterrupt from None
    return answer


def choose(prompt: str, count: int) -> int:
    """
    Indice (da 0) di una scelta numerata da 1 a count; ENTER = la prima
    """
    while True:
        answer = ask(f"{prompt} [1]: ")
        if not answer:
            return 0
        if answer.isdigit() and 1 <= int(answer) <= count:
            return int(answer) - 1
        warn(f"Enter a number from 1 to {count}")


def result_id(kind: str, result: dict[str, Any]) -> str | None:
    match kind:
        case "song":
            return result.get("videoId")
        case "album":
            return result.get("browseId")
        case _:
            return (result.get("browseId") or "").removeprefix(PLAYLIST_BROWSE_PREFIX) or None


def describe(kind: str, result: dict[str, Any]) -> str:
    """
    Riga di un risultato di ricerca: brano - artisti · album · durata, ecc.
    """
    artists = ", ".join(artist_names(result.get("artists")))
    match kind:
        case "song":
            parts = [f"{result.get('title')} - {artists}", (result.get("album") or {}).get("name"), result.get("duration")]
        case "album":
            parts = [f"{result.get('title')} - {artists}", result.get("type"), result.get("year")]
        case _:
            count = f"{result['itemCount']} tracks" if result.get("itemCount") else None
            parts = [result.get("title"), result.get("author"), count]
    return " · ".join(str(p) for p in parts if p)


def search_target(yt: ytmusicapi.YTMusic) -> Target:
    """
    Prompt di ricerca: tipo, testo, risultato da scaricare (ENTER = il primo)
    """
    kinds = "  ".join(f"{number}) {kind}" for number, (kind, _) in enumerate(SEARCH_KINDS, start=1))
    kind, search_filter = SEARCH_KINDS[choose(f"Type: {kinds}", len(SEARCH_KINDS))]
    query = ask("Search: ", required=True)
    try:
        results = yt.search(query, filter=search_filter, limit=SEARCH_LIMIT)
    except Exception as e:
        raise RuntimeError(f"Search failed: {short(e)}") from None
    results = [r for r in results if result_id(kind, r)][:SEARCH_LIMIT]
    if not results:
        raise RuntimeError(f"No {kind} found for '{query}'")
    for number, result in enumerate(results, start=1):
        print(f"{number:>3}) {describe(kind, result)}")
    result = results[choose("Download", len(results))]
    return Target(kind, result_id(kind, result), result if kind == "song" else None)


def url_target(yt: ytmusicapi.YTMusic, url: str) -> Target:
    """
    Brano, album o playlist dall'URL (YouTube Music, ma anche youtube.com e youtu.be).
    watch?v=...&list=... è il brano: è l'URL che si copia mentre suona una playlist
    """
    if "://" not in url:
        url = f"https://{url}"
    host = urllib.parse.urlparse(url).hostname or ""
    if not any(host == h or host.endswith(f".{h}") for h in YOUTUBE_HOSTS):
        raise RuntimeError(f"Not a YouTube Music URL: {url}")
    if m := VIDEO_ID_IN_URL.search(url):
        return Target("song", m.group(1))
    if m := BROWSE_ID_IN_URL.search(url):
        browse_id = m.group(1)
        if browse_id.startswith(ALBUM_BROWSE_PREFIX):
            return Target("album", browse_id)
        if browse_id.startswith(PLAYLIST_BROWSE_PREFIX):
            return Target("playlist", browse_id.removeprefix(PLAYLIST_BROWSE_PREFIX))
    if m := PLAYLIST_ID_IN_URL.search(url):
        list_id = m.group(1)
        if not list_id.startswith(ALBUM_PLAYLIST_PREFIX):
            return Target("playlist", list_id)
        try:
            browse_id = yt.get_album_browse_id(list_id)
        except Exception as e:
            raise RuntimeError(f"Album {list_id}: {short(e)}") from None
        if not browse_id:
            raise RuntimeError(f"Album {list_id} not found")
        return Target("album", browse_id)
    raise RuntimeError(f"Unsupported URL, expected a track, album or playlist: {url}")


def song_item(yt: ytmusicapi.YTMusic, video_id: str) -> dict[str, Any]:
    """
    Dati del brano da un videoId (titolo, artisti, album), come quelli di una playlist
    """
    try:
        tracks = yt.get_watch_playlist(videoId=video_id, limit=1).get("tracks") or []
    except Exception as e:
        raise RuntimeError(f"Track {video_id}: {short(e)}") from None
    # per un video non disponibile YouTube Music risponde con un altro brano
    if not tracks or tracks[0].get("videoId") != video_id:
        raise RuntimeError(f"Track {video_id} not found or unavailable")
    return tracks[0]


def album_items(yt: ytmusicapi.YTMusic, metadata: Metadata, browse_id: str) -> list[dict[str, Any]]:
    """
    Brani dell'album. get_album dà spesso gli id dei videoclip: la playlist audio dell'album
    ha le versioni brano nello stesso ordine, che sostituiscono quegli id anche nell'album in
    cache (così track_info trova il numero di traccia)
    """
    album = metadata.album(browse_id)
    if album is None:
        raise RuntimeError(f"Album {browse_id} not found")
    tracks = album.get("tracks") or []
    if metadata.prefer_song_version and album.get("audioPlaylistId"):
        try:
            songs = [t for t in yt.get_playlist(album["audioPlaylistId"], limit=None).get("tracks") or [] if t]
        except Exception as e:
            warn(f"Album audio playlist unavailable, using the album track list: {short(e)}")
            songs = []
        if len(songs) == len(tracks):
            for track, song in zip(tracks, songs):
                if song.get("videoId"):
                    track["videoId"] = song["videoId"]
    info(f"Album {album.get('title')} - {', '.join(artist_names(album.get('artists')))}: {len(tracks)} tracks")
    ref = {"name": album.get("title"), "id": browse_id}
    return [{**t, "album": ref} for t in tracks if t.get("videoId") and t.get("isAvailable", True)]


def single_playlist(yt: ytmusicapi.YTMusic, config: Config, pid: str) -> FetchedPlaylist:
    """
    Playlist da scaricare una tantum; rifiuta quelle gestite dalla sync, e prende un altro nome
    se il .m3u8 (o la cartella) di una playlist sincronizzata ha già lo stesso
    """
    state = load_state(config.music_dir)
    if pid in state.playlists or pid in {p.id for p in config.playlists}:
        raise RuntimeError(f"Playlist {pid} is in the config: sync it with 'ytm_utility.py -p'")
    try:
        data = yt.get_playlist(pid, limit=None)
    except KeyError:  # ytmusicapi non trova il contenuto: playlist inesistente o non visibile
        raise RuntimeError(f"Playlist {pid} not found (private? it needs the login)") from None
    except Exception as e:
        raise RuntimeError(f"Playlist {pid}: {short(e)}") from None
    items = [t for t in data.get("tracks") or [] if t]
    tracks = [t for t in items if t.get("videoId") and t.get("isAvailable", True)]
    title = data.get("title") or pid
    unavailable = f", {len(items) - len(tracks)} unavailable skipped" if len(items) > len(tracks) else ""
    info(f"Playlist {title}: {len(tracks)} tracks{unavailable}")
    playlist = FetchedPlaylist(PlaylistConfig(pid), title, tracks, clean_name(title, pid))
    synced = {Path(entry["file"]).stem.casefold() for entry in state.playlists.values() if entry.get("file")}
    if playlist.name.casefold() in synced:
        playlist.name = f"{playlist.name} ({pid})"
    return playlist


def download_target(yt: ytmusicapi.YTMusic, config: Config, target: Target) -> int:
    """
    Scarica brano, album o playlist in music_dir senza registrarli nello stato: la sync non li
    elimina mai. Brani e album vanno in Artista/Album/NN - Titolo, le playlist seguono mode e
    hanno un .m3u8. Un file già presente con lo stesso nome viene riusato, non riscaricato
    """
    config.music_dir.mkdir(parents=True, exist_ok=True)
    with single_instance(config.music_dir):
        metadata = Metadata(yt, config.lyrics, config.prefer_song_version)
        playlist = None
        match target.kind:
            case "song":
                items = [target.item or song_item(yt, target.id)]
            case "album":
                items = album_items(yt, metadata, target.id)
            case _:
                playlist = single_playlist(yt, config, target.id)
                items = playlist.tracks

        files: dict[str, str] = {}
        added = present = 0
        with temp_dir(config.music_dir) as tmp:
            def attempt(item: dict[str, Any]) -> None:
                nonlocal added, present
                track = metadata.track_info(item)
                if track.source_id != item["videoId"]:
                    info(f"  using the album version {track.source_id}")
                stem = track_path(config, track, playlist, "") if playlist else library_path(track, "")
                if existing := existing_file(config, stem):
                    info(f"  already present as {existing}")
                    files[item["videoId"]] = existing
                    present += 1
                    return
                files[item["videoId"]] = save_track(track, stem, config, tmp).as_posix()
                added += 1

            errors = process_with_retries(
                items, lambda item: f"{', '.join(artist_names(item.get('artists')))} - {item.get('title')}",
                attempt, config)

        if playlist:
            rel_file = playlist_file(config, playlist)
            path = config.music_dir / rel_file
            path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(path, m3u8_text(playlist, files, config.music_dir, path))
            info(f"Wrote {rel_file}")

    color = GREEN if not errors else RED
    info(f"{color}Done: {added} downloaded, {present} already present, {errors} errors{RESET}")
    return 1 if errors else 0


# ---------------------------------------------------------------- altri comandi

def read_pasted_headers() -> str:
    """
    Legge gli header incollati fino alla prima riga vuota dopo il testo (o EOF):
    gli header copiati dal browser non contengono righe vuote, quindi basta Invio
    """
    print(f"{GREEN}Paste the request headers, then press Enter on an empty line:{RESET}")
    lines: list[str] = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if not line.strip():
            if lines:
                break
            continue  # righe vuote prima dell'incolla: ignorate
        lines.append(line)
    return "\n".join(lines)


def create_auth(auth_file: Path) -> int:
    """
    Crea il file di header dal browser (permessi 600) e verifica che il login funzioni
    """
    print(AUTH_HELP)
    headers_raw = read_pasted_headers()
    if not headers_raw:
        error("No headers pasted")
        return 1
    auth_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    old_umask = os.umask(0o077)  # il file nasce già leggibile solo dal proprietario
    try:
        ytmusicapi.setup(filepath=str(auth_file), headers_raw=headers_raw)
    finally:
        os.umask(old_umask)
    auth_file.chmod(0o600)
    # con cookie non validi YouTube risponde come a un utente non loggato, senza errori:
    # solo i dati dell'account dicono se il login c'è davvero (KeyError se mancano)
    try:
        account = open_ytmusic(auth_file).get_account_info()
    except KeyError:
        auth_file.unlink()
        error("Login not valid: YouTube Music sees these headers as logged out. "
              "Copy them again from a logged-in session")
        return 1
    info(f"{GREEN}Saved {auth_file}, logged in as {account.get('accountName')}{RESET}")
    return 0


def list_playlists(auth_file: Path) -> int:
    """
    Playlist della libreria con l'ID da mettere nella config
    """
    playlists = open_ytmusic(auth_file).get_library_playlists(limit=None)
    print(f"{'ID':<42} {'TRACKS':>6}  TITLE")
    for playlist in playlists:
        print(f"{playlist.get('playlistId', ''):<42} {playlist.get('count') or '':>6}  {playlist.get('title', '')}")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="ytm_utility",
        description="Download tagged audio files from YouTube Music to the music_dir of the config: "
                    "sync your playlists, or download a single track, album or playlist.")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("-p", "--playlist", dest="mode", action="store_const", const="playlist",
                       help="sync the playlists of the config: download new tracks, write .m3u8, "
                            "delete removed tracks")
    modes.add_argument("-s", "--search", dest="mode", action="store_const", const="search",
                       help="search a track, album or playlist and download it")
    modes.add_argument("-u", "--url", dest="mode", action="store_const", const="url",
                       help="download the track, album or playlist of a YouTube Music URL")
    modes.add_argument("--list", dest="mode", action="store_const", const="list",
                       help="list your library playlists with their IDs")
    modes.add_argument("--auth", dest="mode", action="store_const", const="auth",
                       help="create the login file")
    parser.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG,
                        help=f"TOML config file (default: {DEFAULT_CONFIG})")
    parser.add_argument("-n", "--dry-run", action="store_true",
                        help="with -p: show what would be downloaded and deleted, without changing anything")
    parser.add_argument("-V", "--version", action="version", version=SCRIPT_VERSION)
    args = parser.parse_args(argv)
    if args.mode is None:
        parser.print_help()
        return 0
    if args.dry_run and args.mode != "playlist":
        parser.error("-n/--dry-run works only with -p/--playlist")

    try:
        raw = read_config(expand(args.config), required=args.mode in ("playlist", "search", "url"))
        match args.mode:
            case "auth":
                return create_auth(auth_path(raw))
            case "list":
                return list_playlists(auth_path(raw))
            case "playlist":
                return sync(parse_config(raw), args.dry_run)
            case _:
                config = parse_config(raw, need_playlists=False)
                yt = open_ytmusic(config.auth_file, anonymous_ok=True, notify=False)
                target = search_target(yt) if args.mode == "search" else url_target(yt, ask("URL: ", required=True))
                return download_target(yt, config, target)
    except KeyboardInterrupt:
        error("\nInterrupted")
        return 130
    except (RuntimeError, ValueError, OSError, tomllib.TOMLDecodeError, YTMusicError) as e:
        error(str(e))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
