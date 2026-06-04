#
"""
Sunnify (Spotify Downloader)
Copyright (C) 2024 Sunny Patel <sunnypatel124555@gmail.com>

EDUCATIONAL PROJECT DISCLAIMER:
This software is a student portfolio project developed for educational purposes only.
It is intended to demonstrate software engineering skills and is provided free of charge.
Users are solely responsible for ensuring compliance with applicable laws in their jurisdiction.
This software should only be used with content you own or have permission to download.
See DISCLAIMER.md for full terms.

For the program to work, the playlist URL pattern must follow the format of
/playlist/abcdefghijklmnopqrstuvwxyz... If the program stops working, email
<sunnypatel124555@gmail.com> or open an issue in the repository.
"""

__version__ = "2.0.7"

import concurrent.futures
import os
import re
import sys
import threading
import webbrowser

import requests
from mutagen.easyid3 import EasyID3
from mutagen.id3 import APIC, ID3
from PyQt5.QtCore import (
    QEasingCurve,
    QPropertyAnimation,
    QSize,
    Qt,
    QThread,
    pyqtSignal,
    pyqtSlot,
)
from PyQt5.QtGui import QCursor, QFont, QImage, QPixmap
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)
from yt_dlp import YoutubeDL

import spotify_oauth
from spotifydown_api import (
    ExtractionError,
    NetworkError,
    PlaylistClient,
    PlaylistInfo,
    RateLimitError,
    SpotifyDownAPIError,
    detect_spotify_url_type,
    extract_playlist_id,
    sanitize_filename,
)
from Template import Ui_MainWindow


def get_ffmpeg_path():
    """Get path to FFmpeg - checks bundled first, then system paths."""
    # Check bundled FFmpeg first (for PyInstaller builds)
    if getattr(sys, "frozen", False):
        base_path = sys._MEIPASS
        if sys.platform == "win32":
            ffmpeg = os.path.join(base_path, "ffmpeg", "ffmpeg.exe")
        else:
            ffmpeg = os.path.join(base_path, "ffmpeg", "ffmpeg")
        if os.path.exists(ffmpeg):
            return os.path.join(base_path, "ffmpeg")

    # Check common system paths (for homebrew/system installs)
    ffmpeg_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    common_paths = [
        "/opt/homebrew/bin",  # macOS ARM homebrew
        "/usr/local/bin",  # macOS Intel homebrew / Linux
        "/usr/bin",  # Linux system
    ]

    for path in common_paths:
        ffmpeg = os.path.join(path, ffmpeg_name)
        if os.path.exists(ffmpeg):
            return path

    # Check if ffmpeg is in PATH
    import shutil

    ffmpeg_in_path = shutil.which("ffmpeg")
    if ffmpeg_in_path:
        return os.path.dirname(ffmpeg_in_path)

    return None


# Supported output formats. "lossy" means quality/bitrate applies; "lossless"
# means the ffmpeg postprocessor ignores preferredquality.
SUPPORTED_FORMATS = {
    "mp3": {"ext": "mp3", "lossy": True},
    "m4a": {"ext": "m4a", "lossy": True},
    "opus": {"ext": "opus", "lossy": True},
    "flac": {"ext": "flac", "lossy": False},
    "wav": {"ext": "wav", "lossy": False},
}
SUPPORTED_QUALITIES = ("128", "192", "256", "320")

# Resume manifest: a JSON-lines file dropped inside each playlist/album folder
# recording which tracks already downloaded. On a re-run we skip those tracks
# before fetching their metadata, so a huge playlist throttled by Spotify's
# rate limit can be finished across several sessions instead of one long sit
# (closes #40).
MANIFEST_FILENAME = ".sunnify-manifest.jsonl"


def _config_dir() -> str:
    """Return the per-user config directory, creating it if needed."""
    import json as _json  # noqa: F401 (used by load/save)

    if sys.platform == "win32":
        base = os.environ.get("APPDATA", os.path.expanduser("~"))
    elif sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME", os.path.join(os.path.expanduser("~"), ".config"))
    path = os.path.join(base, "Sunnify")
    os.makedirs(path, exist_ok=True)
    return path


def _config_path() -> str:
    return os.path.join(_config_dir(), "config.json")


def load_config() -> dict:
    """Load persisted user config. Missing or corrupt file returns defaults."""
    import json

    defaults = {
        "version": 1,
        "download_path": None,
        "format": "mp3",
        "quality": "192",
        # Spotify OAuth: the Client ID is supplied by the user (free app
        # registered at developer.spotify.com); the refresh token persists the
        # login across restarts. No client secret is stored (PKCE flow).
        "spotify_client_id": None,
        "spotify_refresh_token": None,
    }
    try:
        with open(_config_path(), encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return defaults
        defaults.update({k: v for k, v in data.items() if k in defaults})
        if defaults["format"] not in SUPPORTED_FORMATS:
            defaults["format"] = "mp3"
        if defaults["quality"] not in SUPPORTED_QUALITIES:
            defaults["quality"] = "192"
        return defaults
    except (OSError, json.JSONDecodeError):
        return defaults


def save_config(config: dict) -> None:
    """Persist user config to disk. Best-effort, swallows IO errors."""
    import json

    try:
        with open(_config_path(), "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
    except OSError as exc:
        print(f"[*] Could not save config: {exc}")


def parse_spotify_links(text: str) -> list[str]:
    """Split a pasted blob into candidate link tokens.

    Spotify URLs and URIs contain no whitespace or commas, so splitting on
    those cleanly separates several links pasted at once regardless of whether
    the user used newlines, tabs, commas, or spaces between them. Per-token
    validation is left to DownloadQueue.add.
    """
    return [token for token in re.split(r"[,\s]+", text.strip()) if token]


class QueueItem:
    """One entry in the download queue.

    `label` starts as a provisional placeholder ("Loading playlist…") and is
    replaced once MetadataResolveThread fetches the real name + track count, so
    the queue list reads like "My Mix · 42 songs" or "Song Title - Artist"
    instead of a raw Spotify id.
    """

    def __init__(self, url: str, kind: str, spotify_id: str) -> None:
        self.url = url
        self.kind = kind
        self.spotify_id = spotify_id
        self.label = f"Loading {kind}…"
        self.resolved = False


class DownloadQueue:
    """Ordered, de-duplicated queue of Spotify URLs awaiting download.

    Deliberately UI-independent (no Qt) so the queue rules — validation,
    de-duplication, FIFO ordering — can be unit-tested without spinning up a
    QApplication. MainWindow owns one of these and mirrors it into a list
    widget; the widget is just a view, this object is the source of truth.

    Items are QueueItem objects, but add()/items()/pop_next() keep their
    URL-string contract so the download path (and tests) stay unchanged; the
    richer entries() accessor feeds the list widget its display labels.

    add() validates each URL with detect_spotify_url_type and rejects anything
    that isn't a Spotify track/playlist/album, and silently refuses an exact
    duplicate that is already queued.
    """

    def __init__(self) -> None:
        self._items: list[QueueItem] = []

    def add(self, url: str, label: str | None = None) -> tuple[bool, str]:
        """Append a URL. Returns (added, human-readable message).

        When `label` is given (e.g. an item added from the Spotify library, whose
        name we already know), the item is marked resolved with that label and
        the queue skips the background metadata fetch for it.
        """
        url = (url or "").strip()
        if not url:
            return False, "Please enter a Spotify URL"
        try:
            url_type, spotify_id = detect_spotify_url_type(url)
        except ValueError as exc:
            return False, str(exc)
        if any(item.url == url for item in self._items):
            return False, "Already in queue"
        item = QueueItem(url, url_type, spotify_id)
        if label:
            item.label = label
            item.resolved = True
        self._items.append(item)
        return True, f"Added {url_type} to queue"

    def pop_next(self) -> str | None:
        """Remove and return the next URL, or None when the queue is empty."""
        if not self._items:
            return None
        return self._items.pop(0).url

    def set_resolved(self, url: str, label: str) -> bool:
        """Replace a queued item's display label once its metadata is known."""
        for item in self._items:
            if item.url == url:
                item.label = label
                item.resolved = True
                return True
        return False

    def remove(self, index: int) -> None:
        """Drop the item at `index`; out-of-range indices are a no-op."""
        if 0 <= index < len(self._items):
            del self._items[index]

    def clear(self) -> None:
        self._items.clear()

    def entries(self) -> list[QueueItem]:
        """Return a copy of the pending items (for the list widget view)."""
        return list(self._items)

    def items(self) -> list[str]:
        """Return a copy of the pending URLs in order."""
        return [item.url for item in self._items]

    def __len__(self) -> int:
        return len(self._items)


class MusicScraper(QThread):
    PlaylistCompleted = pyqtSignal(str)
    PlaylistID = pyqtSignal(str)
    song_Album = pyqtSignal(str)
    song_meta = pyqtSignal(dict)
    add_song_meta = pyqtSignal(dict)
    count_updated = pyqtSignal(int)
    dlprogress_signal = pyqtSignal(int)
    Resetprogress_signal = pyqtSignal(int)
    error_signal = pyqtSignal(str)  # Signal for error messages to UI

    # Max concurrent track downloads. 4 is the measured sweet spot:
    # linear speedup through 4, diminishing returns past 6 (CPU-bound ffmpeg).
    MAX_WORKERS = 4

    def __init__(
        self,
        cancel_event: threading.Event | None = None,
        *,
        audio_format: str = "mp3",
        audio_quality: str = "192",
    ):
        super().__init__()
        self.counter = 0  # Initialize counter to zero
        self.session = requests.Session()
        self.spotifydown_api = None
        self._cancel_event = cancel_event or threading.Event()
        self._failed_tracks: list[str] = []  # Track failed downloads
        # Output options. audio_format must be a key of SUPPORTED_FORMATS;
        # audio_quality only applies to lossy formats (mp3/m4a/opus).
        self.audio_format = audio_format if audio_format in SUPPORTED_FORMATS else "mp3"
        self.audio_quality = audio_quality if audio_quality in SUPPORTED_QUALITIES else "192"
        self._counter_lock = threading.Lock()
        self._failed_lock = threading.Lock()
        self._filename_lock = threading.Lock()
        self._manifest_lock = threading.Lock()
        self._manifest_path: str | None = None
        self._in_flight_files: set[str] = set()
        # Set to True during parallel playlist downloads so workers can suppress
        # per-track UI noise (label flicker, thumbnail spam, progress bar jitter)
        # that only makes sense for a single active download.
        self._parallel_mode = False
        self._total_tracks = 0

    def is_cancelled(self) -> bool:
        """Check if cancellation has been requested."""
        return self._cancel_event.is_set()

    def _get_user_friendly_error(self, error: Exception, track_title: str = "") -> str:
        """Convert exception to user-friendly error message."""
        if isinstance(error, RateLimitError):
            return "Rate limited by Spotify - waiting..."
        if isinstance(error, NetworkError):
            return "Network error - retrying..."
        if isinstance(error, ExtractionError):
            return f"Could not access '{track_title}' - may be unavailable"
        if "HTTP Error 429" in str(error):
            return "YouTube rate limit - waiting..."
        error_text = str(error).lower()
        if (
            "no video formats" in error_text
            or "no playable audio source" in error_text
            or "unavailable" in error_text
        ):
            return f"'{track_title}' not found on YouTube"
        return f"Error: {str(error)[:50]}"

    def ensure_spotifydown_api(self):
        if self.spotifydown_api is None:
            self.spotifydown_api = PlaylistClient(session=self.session)
        return self.spotifydown_api

    def sanitize_text(self, text):
        """Sanitize text for filename usage."""
        return sanitize_filename(text, allow_spaces=True)

    def format_playlist_name(self, metadata: PlaylistInfo):
        owner = metadata.owner or "Spotify"
        return f"{metadata.name} - {owner}".strip(" -")

    def prepare_playlist_folder(self, base_folder, playlist_name):
        if not os.path.exists(base_folder):
            os.makedirs(base_folder)
        safe_name = "".join(
            character
            for character in playlist_name
            if character.isalnum() or character in [" ", "_"]
        ).strip()
        if not safe_name:
            safe_name = "Sunnify Playlist"
        playlist_folder = os.path.join(base_folder, safe_name)
        os.makedirs(playlist_folder, exist_ok=True)
        return playlist_folder

    @staticmethod
    def _widen_search(search_query: str) -> str:
        """Search several YouTube results instead of only the top hit.

        A track's #1 result can be region-locked or removed; `ytsearch1`
        fails the whole download in that case (closes #42). Widening to
        `ytsearch5` lets yt-dlp skip unavailable results and download the
        first one that actually plays.
        """
        if search_query.startswith("ytsearch1:"):
            return "ytsearch5:" + search_query[len("ytsearch1:") :]
        return search_query

    @staticmethod
    def _simplify_search(search_query: str) -> str:
        """Strip parenthetical/bracketed qualifiers for a looser fallback.

        Hyper-specific titles (classical works like `(Wiegenlied, Op. 49,
        No. 4)`, tone tracks like `(528 Hz)`) can return zero YouTube
        matches. Dropping the qualifiers widens the net on a second attempt.
        Returns the original query unchanged if there is nothing to strip.
        """
        _, sep, terms = search_query.partition(":")
        if not sep:
            terms = search_query
        stripped = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", terms)
        stripped = re.sub(r"\s+", " ", stripped).strip()
        if not stripped or stripped == terms.strip():
            return search_query
        return f"ytsearch5:{stripped}"

    # Max gap (seconds) between the Spotify track length and a YouTube
    # candidate's length for the candidate to count as the "same" recording.
    # The top YouTube hit is often the music video (extra intro/skit/outro) or
    # an extended/remix cut, which plays as a different song even though the
    # filename is right. Matching on duration steers us to the real audio.
    _DURATION_TOLERANCE_S = 7

    def _select_youtube_match(self, search_query, expected_duration_s):
        """Return the best YouTube watch URL for a search, or None.

        Flat-searches the query (fast, metadata only). The top hit is trusted
        by default (YouTube's relevance ranking is usually right), so behavior
        matches earlier versions for the common case. We only override it when
        its length is clearly off from the Spotify track (the music-video /
        extended-edit case), and then we pick the closest-length candidate.
        This avoids second-guessing a correct top result and accidentally
        preferring a same-length-but-wrong edit (sped-up, nightcore, remix).
        Skips entries with no usable id.
        """
        select_opts = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": True,
            "ignoreerrors": True,
            "retries": 5,
            "socket_timeout": 15,
            "concurrent_fragment_downloads": 4,
        }
        try:
            with YoutubeDL(select_opts) as ydl:
                info = ydl.extract_info(search_query, download=False)
        except Exception:
            return None
        entries = [e for e in (info or {}).get("entries", []) if e and e.get("id")]
        if not entries:
            return None

        chosen = entries[0]
        if expected_duration_s:
            top_duration = chosen.get("duration")
            top_off = top_duration is None or (
                abs(top_duration - expected_duration_s) > self._DURATION_TOLERANCE_S
            )
            # Only look past the top hit when its length is clearly wrong.
            if top_off:
                timed = [e for e in entries if e.get("duration")]
                if timed:
                    chosen = min(timed, key=lambda e: abs(e["duration"] - expected_duration_s))
        return f"https://www.youtube.com/watch?v={chosen['id']}"

    def download_track_audio(self, search_query, destination, expected_duration_s=None):
        # Check for FFmpeg first
        ffmpeg_path = get_ffmpeg_path()
        if not ffmpeg_path:
            raise RuntimeError(
                "FFmpeg not found! Install via: brew install ffmpeg (macOS) "
                "or apt install ffmpeg (Linux)"
            )

        fmt = self.audio_format if self.audio_format in SUPPORTED_FORMATS else "mp3"
        ext = SUPPORTED_FORMATS[fmt]["ext"]
        is_lossy = SUPPORTED_FORMATS[fmt]["lossy"]

        base, _ = os.path.splitext(destination)
        output_template = base + ".%(ext)s"
        postprocessor = {
            "key": "FFmpegExtractAudio",
            "preferredcodec": fmt,
        }
        if is_lossy:
            postprocessor["preferredquality"] = self.audio_quality

        ydl_opts = {
            "format": "bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "outtmpl": output_template,
            "ffmpeg_location": ffmpeg_path,
            "retries": 5,
            "socket_timeout": 15,
            "concurrent_fragment_downloads": 4,
            "ignoreerrors": True,
            "postprocessors": [postprocessor],
        }

        expected_path = base + "." + ext

        # Primary query (widened to 5 results), then a simplified fallback if
        # the first pass produced nothing. For each, pick the duration-closest
        # candidate (avoids grabbing the music video / wrong edit) and download
        # that specific video. Success is decided purely by whether an audio
        # file landed on disk, so a search with no playable source fails loudly
        # instead of silently reporting a path that does not exist.
        queries = [self._widen_search(search_query)]
        fallback = self._simplify_search(search_query)
        if fallback not in queries:
            queries.append(fallback)

        for query in queries:
            video_url = self._select_youtube_match(query, expected_duration_s)
            if not video_url:
                continue
            try:
                with YoutubeDL(ydl_opts) as ydl:
                    ydl.extract_info(video_url, download=True)
            except Exception:
                # Availability/network errors are absorbed by ignoreerrors; the
                # file-exists check below is the single source of truth.
                pass
            if os.path.exists(expected_path):
                return expected_path

        raise RuntimeError("no playable audio source found on YouTube for this track")

    def download_http_file(self, url, destination):
        response = self.session.get(url, stream=True, timeout=60)
        response.raise_for_status()
        total = int(response.headers.get("content-length", 0))
        downloaded = 0
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        with open(destination, "wb") as handle:
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                handle.write(chunk)
                downloaded += len(chunk)
                if total:
                    progress = int(downloaded / total * 100)
                    self.dlprogress_signal.emit(progress)
        return destination

    def _download_one_track(self, track, playlist_folder_path, default_cover_url, track_num=0):
        """Download a single track. Runs inside a ThreadPoolExecutor worker.

        Returns None on success, the track title on failure (for _failed_tracks).
        Qt signals emitted here cross thread boundaries via queued connections,
        which is safe.

        In parallel mode (self._parallel_mode), per-track UI noise (song_meta
        preview, per-byte progress) is suppressed because those widgets are
        single-track and would flicker with N workers in flight. add_song_meta
        still fires so ID3 tags + cover art get written to every mp3.

        track_num (1-based) is passed through to song_meta so the ID3 TRCK
        frame can be populated for playlist ordering.
        """
        if self.is_cancelled():
            return None

        track_title = track.title
        artists = track.artists
        sanitized_title = self.sanitize_text(track_title)
        sanitized_artists = self.sanitize_text(artists)
        filename = f"{sanitized_title} - {sanitized_artists}.mp3"
        filepath = os.path.join(playlist_folder_path, filename)

        # Filename collision guard: two different tracks can sanitize to the
        # same filename (e.g. "Café" vs "Cafe"). Under parallel downloads the
        # naive os.path.exists check has a TOCTOU race where both workers pass
        # the check and clobber each other's files. Claim the filename via a
        # lock; if taken, suffix with track id to de-dupe.
        with self._filename_lock:
            if filepath in self._in_flight_files:
                filepath = os.path.join(
                    playlist_folder_path,
                    f"{sanitized_title} - {sanitized_artists} [{track.id}].mp3",
                )
            self._in_flight_files.add(filepath)

        # Per-track cover enrichment. Spotify's playlist embed trackList does
        # not include per-track cover URLs at all, so without this enrichment
        # every track ends up falling back to default_cover_url (the playlist
        # cover). That's the reported bug: "all 300 songs have the same cover".
        # Fix: when cover_url is missing, fetch /embed/track/{id} which has
        # the real visualIdentity.image. The request runs synchronously
        # inside the worker before the YouTube search, so it adds roughly
        # 100-300ms per track in sequential mode. In parallel mode that
        # per-track cost overlaps with downloads running in other workers,
        # so aggregate wall-clock impact on a full playlist stays small.
        cover_url = track.cover_url
        release_date = track.release_date or ""
        if (
            not cover_url
            and track.id
            and self.spotifydown_api is not None
            and not self.is_cancelled()
        ):
            try:
                enriched = self.spotifydown_api.get_track(track.id)
                if enriched:
                    if enriched.cover_url:
                        cover_url = enriched.cover_url
                    if not release_date and enriched.release_date:
                        release_date = enriched.release_date
            except SpotifyDownAPIError:
                pass  # Fall through to default_cover_url

        cover_url = cover_url or default_cover_url
        album_name = track.album or ""

        song_meta = {
            "title": track_title,
            "artists": artists,
            "album": album_name,
            "releaseDate": release_date,
            "cover": cover_url or "",
            "file": filepath,
            "trackNumber": track_num,
        }

        # Emit song_meta so the preview panel shows the current track. With
        # multiple workers running, this label races between workers and ends
        # up showing whichever track most recently started, which is fine
        # (and better than a blank panel).
        self.song_meta.emit(dict(song_meta))

        try:
            if os.path.exists(filepath):
                self._record_in_manifest(track.id, filepath)
                self.add_song_meta.emit(song_meta)
                self._finish_track_ui(ok=True)
                return None

            search_query = f"ytsearch1:{track_title} {artists} audio"
            expected_dur = (track.duration_ms / 1000) if track.duration_ms else None
            try:
                final_path = self.download_track_audio(
                    search_query, filepath, expected_duration_s=expected_dur
                )
            except Exception as error_status:
                error_msg = self._get_user_friendly_error(error_status, track_title)
                self.error_signal.emit(error_msg)
                print(f"[*] Error downloading '{track_title}': {error_status}")
                with self._failed_lock:
                    self._failed_tracks.append(track_title)
                self._finish_track_ui(ok=False)
                return track_title

            if not final_path or not os.path.exists(final_path):
                self.error_signal.emit(f"'{track_title}' - download failed")
                print(f"[*] Download did not produce an audio file for: {track_title}")
                with self._failed_lock:
                    self._failed_tracks.append(track_title)
                self._finish_track_ui(ok=False)
                return track_title

            self._record_in_manifest(track.id, final_path)
            song_meta["file"] = final_path
            self.add_song_meta.emit(song_meta)
            self._finish_track_ui(ok=True)
            return None
        finally:
            with self._filename_lock:
                self._in_flight_files.discard(filepath)

    def _finish_track_ui(self, ok: bool) -> None:
        """Update counter + progress bar after a track completes or fails."""
        self.increment_counter()
        if self._parallel_mode and self._total_tracks > 0:
            # Aggregate progress across all workers: show how many tracks are
            # done as a percentage. Avoids the N-workers-jittering-one-bar
            # problem where per-byte emits from 4 downloads make the bar jump.
            pct = int(self.counter / self._total_tracks * 100)
            self.dlprogress_signal.emit(min(pct, 100))
        elif ok:
            self.dlprogress_signal.emit(100)

    def _load_manifest(self, folder: str) -> set:
        """Load the set of track IDs already downloaded into `folder`.

        The manifest is a JSON-lines file inside the folder; each line is a
        `{"id", "file"}` record. Entries whose file is missing are ignored so
        a track the user deleted re-downloads. Returns the set of valid IDs
        and arms `_manifest_path` for incremental appends during this run.
        """
        import json

        path = os.path.join(folder, MANIFEST_FILENAME)
        self._manifest_path = path
        done: set[str] = set()
        if not os.path.exists(path):
            return done
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    track_id = record.get("id")
                    filename = record.get("file")
                    if track_id and filename and os.path.exists(os.path.join(folder, filename)):
                        done.add(track_id)
        except OSError:
            return set()
        return done

    def _record_in_manifest(self, track_id, filepath: str) -> None:
        """Append a completed track to the manifest (thread-safe).

        Append-only JSON-lines so recording a track is O(1) regardless of how
        large the playlist is. Failures are swallowed: the manifest is an
        optimization for resuming, never a hard dependency of a download.
        """
        if not track_id or not self._manifest_path:
            return
        import json

        record = json.dumps({"id": track_id, "file": os.path.basename(filepath)})
        with self._manifest_lock:
            try:
                with open(self._manifest_path, "a", encoding="utf-8") as handle:
                    handle.write(record + "\n")
            except OSError:
                pass

    def scrape_playlist(self, spotify_playlist_link, music_folder):
        # Reset mutable state so repeat invocations on the same scraper
        # instance don't carry stale counters or failure lists.
        with self._counter_lock:
            self.counter = 0
        with self._failed_lock:
            self._failed_tracks.clear()
        with self._filename_lock:
            self._in_flight_files.clear()
        self._parallel_mode = False
        self._total_tracks = 0

        # A playlist or an album both flow through here. detect_spotify_url_type
        # returns ("playlist"|"album", id); albums reuse the same embed-parsing
        # path with the album embed endpoint (closes #38).
        content_type, playlist_id = detect_spotify_url_type(spotify_playlist_link)
        if content_type not in ("playlist", "album"):
            raise ValueError("Expected a playlist or album URL")
        self.PlaylistID.emit(playlist_id)

        # Check cancel before doing any network work. Large playlists can
        # spend real time inside iter_playlist_tracks doing spclient + per
        # track embed fetches; if the user already clicked stop we shouldn't
        # bother.
        if self.is_cancelled():
            self.PlaylistCompleted.emit("Download cancelled")
            return

        try:
            spotify_api = self.ensure_spotifydown_api()
        except SpotifyDownAPIError as exc:
            raise RuntimeError(str(exc)) from exc

        metadata = spotify_api.get_playlist_metadata(playlist_id, content_type=content_type)
        playlist_display_name = self.format_playlist_name(metadata)
        self.song_Album.emit(playlist_display_name)

        playlist_folder_path = self.prepare_playlist_folder(music_folder, playlist_display_name)

        # Resume support: skip tracks already downloaded in a previous run of
        # this folder before fetching their (rate-limited) metadata, so a huge
        # playlist can be finished across multiple sessions (closes #40).
        already_done = self._load_manifest(playlist_folder_path)
        if already_done:
            self.error_signal.emit(
                f"Resuming: skipping {len(already_done)} already-downloaded track(s)"
            )

        # Materialize the generator into a list. iter_playlist_tracks is a
        # generator and generators are not thread-safe. Consuming it upfront
        # also lets us pick the right worker count based on track count.
        # Cancel is checked between yields so very large playlists (where
        # iter_playlist_tracks issues hundreds of spclient + per-track embed
        # requests serially) can abort mid-fetch instead of waiting through
        # the full window before the stop button takes effect.
        expected_total = metadata.track_count or 0
        tracks: list = []
        for track in spotify_api.iter_playlist_tracks(
            playlist_id, content_type=content_type, skip_ids=already_done
        ):
            if self.is_cancelled():
                break
            tracks.append(track)
            if expected_total and len(tracks) % 10 == 0:
                self.error_signal.emit(
                    f"Fetching track metadata ({len(tracks)} of {expected_total})..."
                )
        self._total_tracks = len(tracks)

        if self.is_cancelled():
            self.PlaylistCompleted.emit("Download cancelled")
            return

        self.Resetprogress_signal.emit(0)

        # Small playlists don't benefit from parallelism. Keep 1 worker for
        # playlists under 3 tracks to preserve the single-track UI feel.
        worker_count = 1 if len(tracks) < 3 else min(self.MAX_WORKERS, len(tracks))
        self._parallel_mode = worker_count > 1

        if worker_count == 1:
            for idx, track in enumerate(tracks, start=1):
                if self.is_cancelled():
                    break
                # Reset the per-track progress bar at the top of each iteration
                # so the single-track UI behaves the way it always has.
                self.Resetprogress_signal.emit(0)
                self._download_one_track(
                    track, playlist_folder_path, metadata.cover_url, track_num=idx
                )
        else:
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as executor:
                    futures = [
                        executor.submit(
                            self._download_one_track,
                            track,
                            playlist_folder_path,
                            metadata.cover_url,
                            idx,
                        )
                        for idx, track in enumerate(tracks, start=1)
                    ]
                    for future in concurrent.futures.as_completed(futures):
                        if self.is_cancelled():
                            # Cancel remaining futures that haven't started
                            # yet. In-flight downloads check is_cancelled at
                            # their own top and return early.
                            for f in futures:
                                f.cancel()
                            break
                        try:
                            future.result()
                        except Exception as exc:
                            # _download_one_track handles errors internally;
                            # this catches unexpected framework-level
                            # exceptions only. Surface them to the UI instead
                            # of silently logging.
                            msg = f"Unexpected worker error: {exc}"
                            print(f"[*] {msg}")
                            self.error_signal.emit(msg)
            finally:
                # Reset parallel_mode only after the executor has fully shut
                # down (context manager exit waits on in-flight workers). If
                # we reset inside the `with`, workers that are still running
                # after a break would observe False and start emitting
                # single-track UI signals.
                self._parallel_mode = False

        if self.is_cancelled():
            self.PlaylistCompleted.emit("Download cancelled")
            return

        # Report completion with failed track count
        if self._failed_tracks:
            self.PlaylistCompleted.emit(f"Done! {len(self._failed_tracks)} track(s) failed")
        else:
            self.PlaylistCompleted.emit("Download Complete!")

    def returnSPOT_ID(self, link):
        """Extract playlist ID from Spotify URL."""
        return extract_playlist_id(link)

    def scrape_track(self, spotify_track_link, music_folder):
        """Download a single track from Spotify."""
        url_type, track_id = detect_spotify_url_type(spotify_track_link)
        if url_type != "track":
            raise ValueError("Expected a track URL")

        try:
            spotify_api = self.ensure_spotifydown_api()
        except SpotifyDownAPIError as exc:
            raise RuntimeError(str(exc)) from exc

        track = spotify_api.get_track(track_id)
        self.song_Album.emit("Single Track Download")

        if not os.path.exists(music_folder):
            os.makedirs(music_folder)

        self.Resetprogress_signal.emit(0)

        track_title = track.title
        artists = track.artists
        sanitized_title = self.sanitize_text(track_title)
        sanitized_artists = self.sanitize_text(artists)
        filename = f"{sanitized_title} - {sanitized_artists}.mp3"
        filepath = os.path.join(music_folder, filename)

        album_name = track.album or ""
        release_date = track.release_date or ""
        cover_url = track.cover_url

        song_meta = {
            "title": track_title,
            "artists": artists,
            "album": album_name,
            "releaseDate": release_date,
            "cover": cover_url or "",
            "file": filepath,
            "trackNumber": 1,
        }

        self.song_meta.emit(dict(song_meta))

        if os.path.exists(filepath):
            self.add_song_meta.emit(song_meta)
            self.increment_counter()
            self.PlaylistCompleted.emit("Track already exists!")
            return

        # Download via YouTube search
        search_query = f"ytsearch1:{track_title} {artists} audio"
        expected_dur = (track.duration_ms / 1000) if track.duration_ms else None
        try:
            final_path = self.download_track_audio(
                search_query, filepath, expected_duration_s=expected_dur
            )
        except Exception as error_status:
            error_msg = self._get_user_friendly_error(error_status, track_title)
            print(f"[*] Error downloading '{track_title}': {error_status}")
            self.PlaylistCompleted.emit(error_msg)
            return

        if not final_path or not os.path.exists(final_path):
            print(f"[*] Download did not produce an audio file for: {track_title}")
            self.PlaylistCompleted.emit("Download failed - no audio file produced")
            return

        song_meta["file"] = final_path
        self.add_song_meta.emit(song_meta)
        self.increment_counter()
        self.dlprogress_signal.emit(100)
        self.PlaylistCompleted.emit("Download Complete!")

    def increment_counter(self):
        with self._counter_lock:
            self.counter += 1
            current = self.counter
        self.count_updated.emit(current)  # Emit the signal with the updated count


# Scraper Thread
class ScraperThread(QThread):
    progress_update = pyqtSignal(str)

    def __init__(
        self,
        spotify_link,
        music_folder=None,
        cancel_event: threading.Event | None = None,
        *,
        audio_format: str = "mp3",
        audio_quality: str = "192",
    ):
        super().__init__()
        self.spotify_link = spotify_link
        self.music_folder = music_folder or os.path.join(os.getcwd(), "music")
        self._cancel_event = cancel_event or threading.Event()
        self.scraper = MusicScraper(
            cancel_event=self._cancel_event,
            audio_format=audio_format,
            audio_quality=audio_quality,
        )

    def request_cancel(self):
        """Request cancellation of the download."""
        self._cancel_event.set()

    def run(self):
        self.progress_update.emit("Scraping started...")
        try:
            # Detect URL type and handle accordingly
            url_type, _ = detect_spotify_url_type(self.spotify_link)
            if url_type == "track":
                self.scraper.scrape_track(self.spotify_link, self.music_folder)
            else:
                self.scraper.scrape_playlist(self.spotify_link, self.music_folder)
            self.progress_update.emit("Scraping completed.")
        except Exception as e:
            self.progress_update.emit(f"{e}")


class MetadataResolveThread(QThread):
    """Resolve a queued URL's display name + track count off the UI thread.

    Adding a link to the queue should immediately show what it is — a playlist
    name with its song count, or a track's title/artist — rather than a raw id.
    That requires a network call (the same embed endpoints the download uses),
    so it runs here instead of blocking the UI. On any failure it emits a
    type+id fallback label so the queue row is never left stuck on "Loading…".
    """

    resolved = pyqtSignal(str, str, str, int)  # url, kind, display_name, track_count
    failed = pyqtSignal(str, str)  # url, fallback_label

    def __init__(self, url: str):
        super().__init__()
        self.url = url

    def run(self):
        try:
            kind, spotify_id = detect_spotify_url_type(self.url)
        except ValueError:
            self.failed.emit(self.url, self.url)
            return
        try:
            client = PlaylistClient()
            if kind in ("playlist", "album"):
                meta = client.get_playlist_metadata(spotify_id, content_type=kind)
                name = meta.name or kind.capitalize()
                self.resolved.emit(self.url, kind, name, meta.track_count or 0)
            else:
                track = client.get_track(spotify_id)
                title = f"{track.title} - {track.artists}".strip(" -")
                self.resolved.emit(self.url, kind, title or "Track", 1)
        except Exception:
            short = spotify_id if len(spotify_id) <= 16 else spotify_id[:16] + "…"
            self.failed.emit(self.url, f"{kind.capitalize()} · {short}")


class SpotifyLoginThread(QThread):
    """Run the PKCE login off the UI thread: browser → callback → tokens.

    Spawns a loopback server, opens the system browser to Spotify's consent
    page, waits for the redirect, then exchanges the code for tokens. Emits
    succeeded(token_dict) or failed(message). The window keeps a reference so
    the thread isn't garbage-collected mid-flight.
    """

    succeeded = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, client_id: str, redirect_uri: str = spotify_oauth.DEFAULT_REDIRECT_URI):
        super().__init__()
        self.client_id = client_id
        self.redirect_uri = redirect_uri

    def run(self):
        verifier = spotify_oauth.generate_code_verifier()
        challenge = spotify_oauth.code_challenge(verifier)
        state = spotify_oauth.secrets.token_urlsafe(16)
        server = spotify_oauth.CallbackServer(self.redirect_uri)
        try:
            server.start()
            url = spotify_oauth.build_authorize_url(
                self.client_id, self.redirect_uri, challenge, state
            )
            webbrowser.open(url)
            code, returned_state, error = server.wait(timeout=180)
        except spotify_oauth.OAuthError as exc:
            self.failed.emit(str(exc))
            return
        finally:
            server.close()

        if error:
            self.failed.emit(f"Spotify login was denied or cancelled ({error}).")
            return
        if not code:
            self.failed.emit("Spotify login timed out. Please try again.")
            return
        if returned_state != state:
            # Mismatched state means the redirect didn't originate from our
            # request — refuse it rather than trust a possibly forged code.
            self.failed.emit("Login failed a security check (state mismatch).")
            return
        try:
            token = spotify_oauth.exchange_code(self.client_id, code, self.redirect_uri, verifier)
        except spotify_oauth.OAuthError as exc:
            self.failed.emit(str(exc))
            return
        self.succeeded.emit(token)


class SpotifyFetchThread(QThread):
    """Fetch the signed-in user's library (playlists, albums, liked) off-thread."""

    loaded = pyqtSignal(dict)  # {"playlists": [...], "albums": [...], "liked": [...]}
    failed = pyqtSignal(str)

    def __init__(self, access_token: str):
        super().__init__()
        self.access_token = access_token

    def run(self):
        try:
            client = spotify_oauth.SpotifyUserClient(self.access_token)
            self.loaded.emit(
                {
                    "playlists": client.get_playlists(),
                    "albums": client.get_saved_albums(),
                    "liked": client.get_liked_tracks(),
                }
            )
        except spotify_oauth.OAuthError as exc:
            self.failed.emit(str(exc))


def _fetch_cover_bytes(url: str) -> bytes | None:
    """Download cover image bytes, returning None on any failure."""
    if not url:
        return None
    try:
        resp = requests.get(url, timeout=15)
        if resp.status_code == 200 and resp.content:
            return resp.content
    except (requests.RequestException, OSError) as exc:
        print(f"[*] Error fetching cover: {exc}")
    return None


def _write_metadata_mp3(filename: str, tags: dict, cover_bytes: bytes | None) -> None:
    """Write ID3 tags + embedded cover art to an MP3."""
    audio = EasyID3(filename)
    audio["title"] = tags.get("title", "")
    audio["artist"] = tags.get("artists", "")
    audio["album"] = tags.get("album", "")
    audio["date"] = tags.get("releaseDate", "")
    track_num = tags.get("trackNumber") or 0
    if track_num:
        audio["tracknumber"] = str(track_num)
    audio.save()
    if cover_bytes:
        id3 = ID3(filename)
        id3["APIC"] = APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover_bytes)
        id3.save()


def _write_metadata_m4a(filename: str, tags: dict, cover_bytes: bytes | None) -> None:
    """Write iTunes atom tags + embedded cover art to an M4A/MP4."""
    from mutagen.mp4 import MP4, MP4Cover

    audio = MP4(filename)
    audio["\xa9nam"] = tags.get("title", "")
    audio["\xa9ART"] = tags.get("artists", "")
    audio["\xa9alb"] = tags.get("album", "")
    date = tags.get("releaseDate", "")
    if date:
        audio["\xa9day"] = date
    track_num = tags.get("trackNumber") or 0
    if track_num:
        audio["trkn"] = [(int(track_num), 0)]
    if cover_bytes:
        audio["covr"] = [MP4Cover(cover_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()


def _write_metadata_flac(filename: str, tags: dict, cover_bytes: bytes | None) -> None:
    """Write Vorbis comments + embedded cover art to a FLAC."""
    from mutagen.flac import FLAC, Picture

    audio = FLAC(filename)
    audio["title"] = tags.get("title", "")
    audio["artist"] = tags.get("artists", "")
    audio["album"] = tags.get("album", "")
    date = tags.get("releaseDate", "")
    if date:
        audio["date"] = date
    track_num = tags.get("trackNumber") or 0
    if track_num:
        audio["tracknumber"] = str(track_num)
    if cover_bytes:
        pic = Picture()
        pic.type = 3  # Front cover
        pic.mime = "image/jpeg"
        pic.desc = "Cover"
        pic.data = cover_bytes
        audio.add_picture(pic)
    audio.save()


_METADATA_WRITERS = {
    ".mp3": _write_metadata_mp3,
    ".m4a": _write_metadata_m4a,
    ".flac": _write_metadata_flac,
}


class WritingMetaTagsThread(QThread):
    tags_success = pyqtSignal(str)

    def __init__(self, tags, filename):
        super().__init__()
        self.tags = tags
        self.filename = filename

    def run(self):
        """Write tags + cover art synchronously, dispatching on file extension.

        Each container uses a different tag system (ID3 for mp3, iTunes atoms
        for m4a, Vorbis comments for flac). Opus/WAV are skipped with a log
        line; those formats have limited or no standard cover-art story that
        would repay the extra dependency surface for this project's scope.
        """
        try:
            print("[*] FileName : ", self.filename)
            ext = os.path.splitext(self.filename)[1].lower()
            writer = _METADATA_WRITERS.get(ext)
            if writer is None:
                self.tags_success.emit("Tags skipped (unsupported container)")
                return

            cover_bytes = _fetch_cover_bytes(self.tags.get("cover", ""))
            writer(self.filename, self.tags, cover_bytes)
            self.tags_success.emit("Tags added successfully")
        except Exception as e:
            print(f"[*] Error writing meta tags: {e}")


class DownloadThumbnail(QThread):
    thumbnail_ready = pyqtSignal(bytes)  # Signal to safely update UI from main thread

    def __init__(self, url, main_UI):
        super().__init__()
        self.url = url
        self.main_UI = main_UI
        self.thumbnail_ready.connect(self._update_ui)

    def run(self):
        if not self.url:
            return
        try:
            response = requests.get(self.url, stream=True, timeout=10)
            if response.status_code == 200:
                self.thumbnail_ready.emit(response.content)
        except Exception:
            pass  # Silently fail for thumbnails

    def _update_ui(self, data):
        """Update UI from main thread via signal."""
        pic = QImage()
        pic.loadFromData(data)
        self.main_UI.CoverImg.setPixmap(QPixmap(pic))
        self.main_UI.CoverImg.show()


class SettingsDialog(QDialog):
    """Download folder + audio format + quality in one dialog."""

    def __init__(self, parent, config: dict):
        super().__init__(parent)
        self.setWindowTitle("Sunnify Settings")
        self.setModal(True)
        # Min width + resizable so the full path fits on any screen; wider
        # default because macOS path strings are long (`/Users/.../Music/...`).
        self.setMinimumWidth(560)
        self.resize(620, self.sizeHint().height())
        self._config = dict(config)

        # QLineEdit (read-only) handles arbitrarily long paths cleanly: it
        # elides mid-path with horizontal scroll on focus, rather than
        # truncating and leaving the user guessing. Tooltip always shows the
        # full value.
        self._folder_label = QLineEdit(self._config.get("download_path") or "(not set)")
        self._folder_label.setReadOnly(True)
        self._folder_label.setFrame(False)
        self._folder_label.setCursorPosition(0)
        self._folder_label.setToolTip(self._folder_label.text())
        self._folder_label.setStyleSheet("QLineEdit { background: transparent; padding: 0; }")
        browse = QPushButton("Choose folder")
        browse.clicked.connect(self._choose_folder)

        folder_row = QHBoxLayout()
        folder_row.addWidget(self._folder_label, 1)
        folder_row.addWidget(browse)

        self._format_cb = QComboBox()
        for key in SUPPORTED_FORMATS:
            self._format_cb.addItem(key)
        self._format_cb.setCurrentText(self._config.get("format", "mp3"))
        self._format_cb.currentTextChanged.connect(self._on_format_change)

        self._quality_cb = QComboBox()
        for q in SUPPORTED_QUALITIES:
            self._quality_cb.addItem(f"{q} kbps")
        current_q = self._config.get("quality", "192")
        self._quality_cb.setCurrentText(f"{current_q} kbps")
        self._on_format_change(self._format_cb.currentText())

        # Spotify Client ID for the optional "Log in with Spotify" feature.
        # Empty is fine — login is only attempted when the user clicks it.
        self._client_id_edit = QLineEdit(self._config.get("spotify_client_id") or "")
        self._client_id_edit.setPlaceholderText("(optional) for 'Log in with Spotify'")
        self._client_id_edit.setToolTip(
            "Create a free app at developer.spotify.com, add the redirect URI\n"
            f"{spotify_oauth.DEFAULT_REDIRECT_URI}\n"
            "then paste the app's Client ID here. No client secret is needed."
        )
        client_id_help = QLabel(
            "Register a free app at developer.spotify.com → add redirect URI "
            f"<code>{spotify_oauth.DEFAULT_REDIRECT_URI}</code> → paste its Client ID."
        )
        client_id_help.setWordWrap(True)
        client_id_help.setStyleSheet("color: gray; font-size: 11px;")

        form = QFormLayout()
        form.addRow("Download folder:", folder_row)
        form.addRow("Audio format:", self._format_cb)
        form.addRow("Audio quality:", self._quality_cb)
        form.addRow("Spotify Client ID:", self._client_id_edit)
        form.addRow("", client_id_help)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(btns)

    def _choose_folder(self):
        start = (
            self._folder_label.text()
            if os.path.isdir(self._folder_label.text())
            else os.path.expanduser("~")
        )
        folder = QFileDialog.getExistingDirectory(
            self,
            "Select Download Folder",
            start,
            QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks,
        )
        if folder:
            # Only append "Sunnify" when the user picked a non-Sunnify folder,
            # otherwise re-selecting the existing destination creates nested
            # Sunnify/Sunnify/... paths.
            chosen = (
                folder
                if os.path.basename(folder.rstrip(os.sep)) == "Sunnify"
                else os.path.join(folder, "Sunnify")
            )
            self._folder_label.setText(chosen)
            self._folder_label.setCursorPosition(0)
            self._folder_label.setToolTip(chosen)

    def _on_format_change(self, fmt: str) -> None:
        """Lossless formats (flac/wav) ignore the bitrate selector."""
        is_lossy = SUPPORTED_FORMATS.get(fmt, {}).get("lossy", True)
        self._quality_cb.setEnabled(is_lossy)

    def result_config(self) -> dict:
        self._config["download_path"] = self._folder_label.text()
        self._config["format"] = self._format_cb.currentText()
        self._config["quality"] = self._quality_cb.currentText().split()[0]
        self._config["spotify_client_id"] = self._client_id_edit.text().strip() or None
        return self._config


class SpotifyLibraryDialog(QDialog):
    """Browse the signed-in user's Spotify library and queue items from it.

    Three tabs — Playlists, Albums, Liked Songs. Playlists and albums queue a
    single URL each (the existing pipeline expands them at download time). Liked
    Songs has no URL of its own, so it queues each saved track individually.
    Items already known by name are added with a pre-resolved label so the queue
    doesn't re-fetch metadata it was just handed.
    """

    def __init__(self, parent, library: dict, add_callback):
        super().__init__(parent)
        self.setWindowTitle("My Spotify")
        self.setModal(True)
        self.setMinimumSize(460, 440)
        self.resize(520, 520)
        self._add = add_callback
        self._liked = library.get("liked", [])

        # Each row carries (display text, queue URL, pre-resolved queue label).
        # "__liked__" is a sentinel URL for the single Liked Songs summary row.
        playlist_rows = [
            (
                f"{p['name']}  —  {p['track_count']} songs",
                p["url"],
                f"{p['name']} · {p['track_count']} songs",
            )
            for p in library.get("playlists", [])
        ]
        album_rows = [
            (
                f"{a['name']}  —  {a['track_count']} songs · {a['artists']}",
                a["url"],
                f"{a['name']} · {a['track_count']} songs",
            )
            for a in library.get("albums", [])
        ]
        liked_rows = (
            [(f"Liked Songs  —  {len(self._liked)} saved songs", "__liked__", "")]
            if self._liked
            else []
        )

        self._tabs = QTabWidget()
        self._tabs.addTab(self._tab_page(playlist_rows), "Playlists")
        self._tabs.addTab(self._tab_page(album_rows), "Albums")
        self._tabs.addTab(self._tab_page(liked_rows), "Liked Songs")

        close = QDialogButtonBox(QDialogButtonBox.Close)
        close.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        hint = QLabel("Select an item and click “Add to Queue” (or double-click it).")
        hint.setStyleSheet("color: gray;")
        layout.addWidget(hint)
        layout.addWidget(self._tabs, 1)
        layout.addWidget(close)

    def _tab_page(self, rows):
        """Build one tab: a list of rows plus an 'Add to Queue' button."""
        widget = QListWidget()
        widget.setSelectionMode(QAbstractItemView.ExtendedSelection)
        for display, url, label in rows:
            item = QListWidgetItem(display)
            item.setData(Qt.UserRole, url)
            item.setData(Qt.UserRole + 1, label)
            widget.addItem(item)
        widget.itemDoubleClicked.connect(self._add_item)

        page = QWidget()
        col = QVBoxLayout(page)
        if widget.count() == 0:
            empty = QLabel("Nothing here yet.")
            empty.setStyleSheet("color: gray;")
            col.addWidget(empty)
        col.addWidget(widget, 1)
        add_btn = QPushButton("Add to Queue")
        add_btn.clicked.connect(lambda: self._add_selected(widget))
        col.addWidget(add_btn)
        return page

    def _add_selected(self, list_widget):
        selected = list_widget.selectedItems()
        if not selected:
            self.parent().statusMsg.setText("Select an item first")
            return
        for item in selected:
            self._add_item(item)

    def _add_item(self, item):
        url = item.data(Qt.UserRole)
        if url == "__liked__":
            self._add_liked_songs()
            return
        self._add(url, item.data(Qt.UserRole + 1))

    def _add_liked_songs(self):
        added = sum(1 for track in self._liked if self._add(track["url"], track["label"]))
        self.parent().statusMsg.setText(f"Added {added} liked song(s) to queue")


# Main Window
class MainWindow(QMainWindow, Ui_MainWindow):
    def __init__(self):
        """MainWindow constructor"""
        super().__init__()
        self.setupUi(self)

        # Load persisted user config so format/quality/folder survive restarts
        self._config = load_config()
        self.download_path = self._config.get("download_path") or self._get_default_download_path()
        self._download_path_set = bool(self._config.get("download_path"))
        self._active_threads = []  # Keep references to running threads to prevent GC crashes
        self._is_downloading = False  # Track download state for stop button
        self._cancel_event = threading.Event()  # Event for cooperative thread cancellation
        # Link queue: paste several Spotify URLs and Sunnify works through them
        # one at a time. _stop_requested distinguishes a user-initiated stop
        # (drain + halt the queue) from a normal between-items handoff.
        self._queue = DownloadQueue()
        self._stop_requested = False
        self._batch_count = 0  # items processed in the current queue run
        self._resolve_pending: list[str] = []  # URLs awaiting metadata resolution
        self._resolving = False  # a MetadataResolveThread is currently running

        self.SONGINFORMATION.setGraphicsEffect(
            QGraphicsDropShadowEffect(blurRadius=25, xOffset=2, yOffset=2)
        )
        self._build_queue_ui()
        # Everything flows through the queue: Enter (or "+ Add") only stages the
        # link, it never starts a download. The Download button is what kicks off
        # processing. Routing Enter to add (not to the button) also avoids the
        # Enter key hitting the "Stop" action the button becomes mid-download.
        self.PlaylistLink.returnPressed.connect(self._on_add_to_queue)
        self.PlaylistLink.setToolTip(
            "Paste one or more Spotify URLs (separated by spaces, commas, tabs, or "
            "newlines) and press Enter or '+ Add' to queue them"
        )
        self.DownloadBtn.clicked.connect(self.on_returnButton)

        self.showPreviewCheck.stateChanged.connect(self.show_preview)

        self.Closed.clicked.connect(self.exitprogram)
        self.Select_Home.clicked.connect(self.Linkedin)
        self.SettingsBtn.clicked.connect(self.open_settings)

        # Hide the Album row in the preview panel: Spotify's unauthenticated
        # embed endpoints do not expose album name anywhere we can reach it,
        # so the field would always be blank. A missing row reads better than
        # a permanently empty label.
        self.label_8.hide()
        self.AlbumText.hide()

    def _build_queue_ui(self):
        """Make the queue the centre of the left panel and add its widgets.

        Everything is repositioned programmatically rather than in Template.py:
        that file is generated by pyuic5 and warns that hand edits are
        overwritten on regeneration, so the layout overrides live here. The new
        top-to-bottom order in the fixed 750x500 window is:

            URL field → [+ Add] [Download] → Download Queue list →
            now-downloading name → counter → status → options → progress.
        """
        # --- Paste section: full-width field, then the two action buttons ---
        self.PlaylistLink.setGeometry(20, 60, 280, 32)
        self.AddToQueueBtn = QPushButton("+ Add", self.frame)
        self.AddToQueueBtn.setGeometry(150, 96, 72, 28)
        self.AddToQueueBtn.setFont(QFont("Arial", 10, QFont.Bold))
        self.AddToQueueBtn.setToolTip("Add the URL above to the download queue")
        self.AddToQueueBtn.clicked.connect(self._on_add_to_queue)
        self.AddToQueueBtn.setStyleSheet(
            "QPushButton {"
            "  background-color: rgba(80, 140, 255, 210);"
            "  color: white;"
            "  border-radius: 5px;"
            "  font-weight: bold;"
            "}"
            "QPushButton:hover { background-color: rgba(80, 140, 255, 255); }"
            "QPushButton:pressed {"
            "  padding-left: 1px;"
            "  padding-top: 1px;"
            "  background-color: rgba(60, 110, 215, 255);"
            "}"
        )
        # Download sits immediately to the right of "+ Add". It starts working
        # through the queue (and doubles as Stop while running).
        self.DownloadBtn.setGeometry(228, 96, 72, 28)
        self.DownloadBtn.setToolTip("Start downloading everything in the queue")

        # "Spotify" opens the user's library (logging in first if needed) so they
        # can add playlists/albums/liked songs to the queue without copy-pasting
        # URLs. Spotify-green to read as the account action.
        self.SpotifyBtn = QPushButton("Spotify", self.frame)
        self.SpotifyBtn.setGeometry(20, 96, 122, 28)
        self.SpotifyBtn.setFont(QFont("Arial", 10, QFont.Bold))
        self.SpotifyBtn.setToolTip(
            "Log in and browse your Spotify playlists, albums, and liked songs"
        )
        self.SpotifyBtn.clicked.connect(self.open_spotify_library)
        self.SpotifyBtn.setStyleSheet(
            "QPushButton {"
            "  background-color: rgba(30, 215, 96, 210);"
            "  color: white;"
            "  border-radius: 5px;"
            "  font-weight: bold;"
            "}"
            "QPushButton:hover { background-color: rgba(30, 215, 96, 255); }"
            "QPushButton:pressed {"
            "  padding-left: 1px;"
            "  padding-top: 1px;"
            "  background-color: rgba(20, 180, 80, 255);"
            "}"
        )

        # --- Queue list, directly under the paste section ---
        self.QueueHeader = QLabel("Download Queue", self.frame)
        self.QueueHeader.setGeometry(20, 132, 280, 16)
        header_font = QFont("Arial", 9)
        header_font.setBold(True)
        self.QueueHeader.setFont(header_font)

        self.QueueList = QListWidget(self.frame)
        self.QueueList.setGeometry(20, 150, 280, 104)
        self.QueueList.setFont(QFont("Arial", 9))
        # Pending items only — double-clicking one removes it. Selection is
        # single-row; the list is purely a remove affordance, not a reorder UI.
        self.QueueList.setSelectionMode(QAbstractItemView.SingleSelection)
        self.QueueList.itemDoubleClicked.connect(self._on_queue_remove)
        self.QueueList.setToolTip("Double-click an item to remove it from the queue")
        self.QueueList.setStyleSheet(
            "QListWidget {"
            "  background-color: rgba(255, 255, 255, 160);"
            "  border: 1px solid rgba(0, 0, 0, 40);"
            "  border-radius: 5px;"
            "  color: rgb(0, 0, 0);"
            "}"
            "QListWidget::item:selected {"
            "  background-color: rgba(30, 215, 96, 200);"
            "  color: white;"
            "}"
        )

        # --- Re-flow the remaining widgets below the queue ---
        # AlbumName shows the active playlist; MainSongName the active song.
        self.AlbumName.setGeometry(20, 258, 280, 20)
        self.MainSongName.setGeometry(20, 280, 280, 30)
        self.MainSongName.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        # The status/counter/options rows live in their layout-holder widgets.
        self.horizontalLayoutWidget_4.setGeometry(20, 312, 280, 24)  # counter
        self.horizontalLayoutWidget_3.setGeometry(20, 338, 280, 24)  # status
        self.horizontalLayoutWidget_5.setGeometry(20, 368, 280, 27)  # options
        # "Spotify Song Name :" was a static placeholder that never updated and
        # only duplicates what the queue + now-downloading name already show.
        self.PlaylistMsg_2.hide()

    def _get_default_download_path(self):
        """Get a sensible default download path that's writable."""
        # Try user's Music folder first
        home = os.path.expanduser("~")
        music_folder = os.path.join(home, "Music", "Sunnify")

        # On Windows, Music might be in a different location
        if sys.platform == "win32":
            try:
                import winreg

                key = winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
                )
                music_folder = os.path.join(winreg.QueryValueEx(key, "My Music")[0], "Sunnify")
                winreg.CloseKey(key)
            except Exception:
                music_folder = os.path.join(home, "Music", "Sunnify")

        return music_folder

    def _ensure_download_path(self):
        """Ensure download path exists and is writable. Returns True if valid."""
        try:
            os.makedirs(self.download_path, exist_ok=True)
            # Test write access
            test_file = os.path.join(self.download_path, ".sunnify_test")
            with open(test_file, "w") as f:
                f.write("test")
            os.remove(test_file)
            return True
        except OSError:
            return False

    def _prompt_download_location(self):
        """Prompt user to select download location. Returns True if selected."""
        folder = QFileDialog.getExistingDirectory(
            self,
            "Select Download Folder",
            os.path.expanduser("~"),
            QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks,
        )
        if folder:
            # Keep downloads contained in a "Sunnify" subfolder, but avoid
            # creating nested Sunnify/Sunnify/... paths when the user picked
            # a folder that's already named Sunnify.
            if os.path.basename(folder.rstrip(os.sep)) == "Sunnify":
                self.download_path = folder
            else:
                self.download_path = os.path.join(folder, "Sunnify")
            self._download_path_set = True
            self._config["download_path"] = self.download_path
            save_config(self._config)
            return True
        return False

    def open_settings(self):
        """Full settings dialog: folder + audio format + bitrate."""
        cfg_for_dialog = dict(self._config)
        cfg_for_dialog["download_path"] = self.download_path
        dialog = SettingsDialog(self, cfg_for_dialog)
        if dialog.exec_() == QDialog.Accepted:
            new = dialog.result_config()
            if new.get("download_path"):
                self.download_path = new["download_path"]
                self._download_path_set = True
            self._config.update(
                {
                    "download_path": self.download_path,
                    "format": new.get("format", "mp3"),
                    "quality": new.get("quality", "192"),
                    "spotify_client_id": new.get("spotify_client_id"),
                }
            )
            save_config(self._config)
            self.statusMsg.setText("Settings saved")

    def _on_add_to_queue(self):
        """Enter / "+ Add": stage the URL in the queue. Never starts a download.

        Adding is intentionally decoupled from starting — the Download button is
        the one trigger that begins processing. This lets the user build up a
        queue (or keep pasting links mid-download) without anything kicking off
        until they're ready.
        """
        self._enqueue_current()

    def _add_url_to_queue(self, url, label=None) -> bool:
        """Add a single URL (from the Spotify library) to the queue.

        Used as the SpotifyLibraryDialog callback. `label` is the name we
        already know, so the queue shows it immediately and skips re-fetching
        metadata. Returns whether it was actually added (False = dup/invalid).
        """
        added, message = self._queue.add(url, label=label)
        if added:
            self._refresh_queue_widget()
        else:
            self.statusMsg.setText(message)
        return added

    # --- Spotify login + library --------------------------------------

    def open_spotify_library(self):
        """Spotify button: ensure we're logged in, then show the library dialog."""
        client_id = self._config.get("spotify_client_id")
        if not client_id:
            QMessageBox.information(
                self,
                "Spotify Client ID needed",
                "To log in with Spotify, open Settings (gear icon) and paste a "
                "Client ID.\n\nCreate a free app at developer.spotify.com, add the "
                f"redirect URI:\n{spotify_oauth.DEFAULT_REDIRECT_URI}\n\nthen copy "
                "its Client ID into Settings. No client secret is required.",
            )
            return

        refresh_token = self._config.get("spotify_refresh_token")
        if refresh_token:
            # Already linked: refresh the access token and go straight to library.
            self.statusMsg.setText("Connecting to Spotify…")
            try:
                token = spotify_oauth.refresh_access_token(client_id, refresh_token)
            except spotify_oauth.OAuthError:
                token = None
            if token and token.get("access_token"):
                # Spotify may rotate the refresh token; keep the newest.
                if token.get("refresh_token"):
                    self._config["spotify_refresh_token"] = token["refresh_token"]
                    save_config(self._config)
                self._load_spotify_library(token["access_token"])
                return
            # Stored token no longer valid — fall through to a fresh login.
            self._config["spotify_refresh_token"] = None
            save_config(self._config)

        self._start_spotify_login(client_id)

    def _start_spotify_login(self, client_id):
        self.statusMsg.setText("Opening Spotify login in your browser…")
        self.SpotifyBtn.setEnabled(False)
        thread = SpotifyLoginThread(client_id)
        thread.succeeded.connect(self._on_spotify_logged_in)
        thread.failed.connect(self._on_spotify_login_failed)
        self._active_threads.append(thread)
        thread.finished.connect(lambda: self._cleanup_thread(thread))
        thread.start()

    @pyqtSlot(dict)
    def _on_spotify_logged_in(self, token):
        self.SpotifyBtn.setEnabled(True)
        if token.get("refresh_token"):
            self._config["spotify_refresh_token"] = token["refresh_token"]
            save_config(self._config)
        access_token = token.get("access_token")
        if not access_token:
            self.statusMsg.setText("Spotify login failed")
            return
        self.statusMsg.setText("Connected to Spotify")
        self._load_spotify_library(access_token)

    @pyqtSlot(str)
    def _on_spotify_login_failed(self, message):
        self.SpotifyBtn.setEnabled(True)
        self.statusMsg.setText(message)
        QMessageBox.warning(self, "Spotify login failed", message)

    def _load_spotify_library(self, access_token):
        self.statusMsg.setText("Loading your Spotify library…")
        self.SpotifyBtn.setEnabled(False)
        thread = SpotifyFetchThread(access_token)
        thread.loaded.connect(self._on_spotify_library_loaded)
        thread.failed.connect(self._on_spotify_library_failed)
        self._active_threads.append(thread)
        thread.finished.connect(lambda: self._cleanup_thread(thread))
        thread.start()

    @pyqtSlot(dict)
    def _on_spotify_library_loaded(self, library):
        self.SpotifyBtn.setEnabled(True)
        counts = (
            len(library.get("playlists", [])),
            len(library.get("albums", [])),
            len(library.get("liked", [])),
        )
        self.statusMsg.setText(
            f"Spotify: {counts[0]} playlists, {counts[1]} albums, {counts[2]} liked"
        )
        dialog = SpotifyLibraryDialog(self, library, self._add_url_to_queue)
        dialog.exec_()

    @pyqtSlot(str)
    def _on_spotify_library_failed(self, message):
        self.SpotifyBtn.setEnabled(True)
        self.statusMsg.setText(message)
        QMessageBox.warning(self, "Spotify", f"Could not load your library:\n{message}")

    def _enqueue_current(self):
        """Validate + queue whatever is in the link field, then clear it.

        Supports pasting several links at once separated by newlines, tabs,
        commas, or spaces — each is validated and added independently. On
        success, kicks off an async metadata fetch per added link so the queued
        rows show playlist name + song count (or track title) instead of a raw
        id.
        """
        text = self.PlaylistLink.text().strip()
        if not text:
            return

        tokens = parse_spotify_links(text)
        added_count = 0
        last_message = ""
        for token in tokens:
            ok, message = self._queue.add(token)
            last_message = message
            if ok:
                added_count += 1
                self._resolve_metadata(token)

        if added_count:
            self.PlaylistLink.clear()
            self._refresh_queue_widget()

        total = len(tokens)
        if added_count == 1 and total == 1:
            self.statusMsg.setText(last_message)  # e.g. "Added playlist to queue"
        elif added_count and added_count < total:
            self.statusMsg.setText(
                f"Added {added_count} of {total} links ({total - added_count} skipped)"
            )
        elif added_count > 1:
            self.statusMsg.setText(f"Added {added_count} links to queue")
        elif added_count == 0:
            # Nothing valid — surface the last reason (invalid URL / duplicate).
            self.statusMsg.setText(last_message or "Please enter a Spotify URL")

    def _resolve_metadata(self, url):
        """Queue a URL for metadata resolution, resolving one at a time.

        Serialized on purpose: a paste of many links would otherwise fire one
        network request per link simultaneously and risk tripping Spotify's
        embed-endpoint rate limit. Rows fill in progressively as each resolves.
        """
        self._resolve_pending.append(url)
        self._pump_resolve()

    def _pump_resolve(self):
        """Start the next metadata fetch if one isn't already running."""
        if self._resolving or not self._resolve_pending:
            return
        url = self._resolve_pending.pop(0)
        self._resolving = True
        thread = MetadataResolveThread(url)
        thread.resolved.connect(self._on_metadata_resolved)
        thread.failed.connect(self._on_metadata_failed)
        self._active_threads.append(thread)

        def _done():
            self._cleanup_thread(thread)
            self._resolving = False
            self._pump_resolve()

        thread.finished.connect(_done)
        thread.start()

    @pyqtSlot(str, str, str, int)
    def _on_metadata_resolved(self, url, kind, name, count):
        """Replace a queued row's placeholder with the resolved name + count."""
        if kind in ("playlist", "album"):
            songs = "song" if count == 1 else "songs"
            label = f"{name} · {count} {songs}" if count else name
        else:
            label = name
        if self._queue.set_resolved(url, label):
            self._refresh_queue_widget()

    @pyqtSlot(str, str)
    def _on_metadata_failed(self, url, fallback):
        """Metadata fetch failed: show a type+id fallback instead of 'Loading…'."""
        if self._queue.set_resolved(url, fallback):
            self._refresh_queue_widget()

    def _refresh_queue_widget(self):
        """Mirror the DownloadQueue model into the list widget + header count."""
        self.QueueList.clear()
        for item in self._queue.entries():
            self.QueueList.addItem(item.label)
        count = len(self._queue)
        self.QueueHeader.setText(f"Download Queue ({count})" if count else "Download Queue")

    def _on_queue_remove(self, item):
        """Double-click handler: drop the clicked row from the pending queue."""
        self._queue.remove(self.QueueList.row(item))
        self._refresh_queue_widget()

    @pyqtSlot()
    def on_returnButton(self):
        # The Download button doubles as Stop while a download is running.
        if self._is_downloading:
            self._stop_download()
            return
        self._enqueue_current()
        self._start_queue()

    def _start_queue(self):
        """Begin working through the queue, prompting for a folder once.

        Folder validation lives here (not in _start_download) so the user is
        asked at most once per run, not before every queued item.
        """
        if not len(self._queue):
            self.statusMsg.setText("Queue is empty - paste a Spotify URL")
            return

        # ALWAYS prompt for download location on first download
        if not self._download_path_set:
            self.statusMsg.setText("Select download location...")
            if not self._prompt_download_location():
                self.statusMsg.setText("Download cancelled - no folder selected")
                return

        # Verify the selected path is still writable
        if not self._ensure_download_path():
            self.statusMsg.setText("Cannot write to download folder")
            QMessageBox.warning(
                self,
                "Invalid Download Location",
                f"Cannot write to:\n{self.download_path}\n\nPlease select a different folder.",
            )
            if not self._prompt_download_location():
                return

        self._stop_requested = False
        self._batch_count = 0
        self._start_next_in_queue()

    def _start_next_in_queue(self):
        """Pop the next queued URL and kick off its download thread."""
        url = self._queue.pop_next()
        self._refresh_queue_widget()
        if url is None:
            return
        self._batch_count += 1

        # Reset cancel event and set downloading state
        self._cancel_event = threading.Event()
        self._is_downloading = True
        self.DownloadBtn.setText("Stop")

        try:
            url_type, _ = detect_spotify_url_type(url)
            remaining = len(self._queue)
            suffix = f" ({remaining} more queued)" if remaining else ""
            self.statusMsg.setText(f"Detected: {url_type}{suffix}")
        except ValueError as e:
            # A malformed URL slipped through (queue validates on add, so this
            # is defensive): skip it and move on to the next item.
            self.statusMsg.setText(str(e))
            if len(self._queue):
                self._start_next_in_queue()
            else:
                self._reset_idle()
            return

        self.scraper_thread = ScraperThread(
            url,
            self.download_path,
            cancel_event=self._cancel_event,
            audio_format=self._config.get("format", "mp3"),
            audio_quality=self._config.get("quality", "192"),
        )
        self.scraper_thread.progress_update.connect(self.update_progress)
        self.scraper_thread.finished.connect(self.thread_finished)
        self.scraper_thread.scraper.song_Album.connect(self.update_AlbumName)
        self.scraper_thread.scraper.song_meta.connect(self.update_song_META)
        self.scraper_thread.scraper.add_song_meta.connect(self.add_song_META)
        self.scraper_thread.scraper.dlprogress_signal.connect(self.update_song_progress)
        self.scraper_thread.scraper.Resetprogress_signal.connect(self.Reset_song_progress)
        self.scraper_thread.scraper.PlaylistCompleted.connect(lambda x: self.statusMsg.setText(x))
        self.scraper_thread.scraper.error_signal.connect(lambda x: self.statusMsg.setText(x))

        # Connect the count_updated signal to the update_counter slot
        self.scraper_thread.scraper.count_updated.connect(self.update_counter)

        self.scraper_thread.start()

    def _stop_download(self):
        """Stop the current download gracefully using cooperative cancellation.

        Also marks the queue as stopped so thread_finished halts instead of
        rolling on to the next queued link.
        """
        self.statusMsg.setText("Stopping download...")
        self.DownloadBtn.setEnabled(False)
        self._stop_requested = True

        # Signal cancellation via event (thread checks this periodically)
        self._cancel_event.set()

        if hasattr(self, "scraper_thread") and self.scraper_thread.isRunning():
            self.scraper_thread.request_cancel()
            # Thread will finish current track and exit; UI resets via thread_finished signal

    def thread_finished(self):
        """One queued item finished: advance to the next, or go idle.

        Between items _is_downloading stays True so the button keeps reading
        "Stop" and freshly pasted links keep queueing. We only fully reset once
        the queue drains or the user requested a stop.
        """
        if hasattr(self, "scraper_thread"):
            self.scraper_thread.deleteLater()  # Clean up the thread properly

        if not self._stop_requested and len(self._queue):
            self._start_next_in_queue()
            return

        if self._stop_requested:
            # User stopped: discard whatever was still queued.
            self._queue.clear()
            self._refresh_queue_widget()
            self.statusMsg.setText("Stopped")
        elif self._batch_count > 1:
            # Finished a multi-link batch — replace the last item's per-playlist
            # message with a batch-level one. A single-link run keeps its
            # original "Download Complete!" message untouched.
            self.statusMsg.setText(f"Queue complete - {self._batch_count} links done")
        self._reset_idle()

    def _reset_idle(self):
        """Return the UI to its not-downloading resting state."""
        self._is_downloading = False
        self._stop_requested = False
        self.DownloadBtn.setText("Download")
        self.DownloadBtn.setEnabled(True)

    def update_progress(self, message):
        self.statusMsg.setText(message)

    @pyqtSlot(dict)
    def update_song_META(self, song_meta):
        """Update UI with current track info (called BEFORE download starts)."""
        if self.showPreviewCheck.isChecked():
            cover_url = song_meta.get("cover", "")
            if cover_url:
                thumb_thread = DownloadThumbnail(cover_url, self)
                self._active_threads.append(thumb_thread)
                thumb_thread.finished.connect(lambda: self._cleanup_thread(thumb_thread))
                thumb_thread.start()
            artists_full = song_meta.get("artists", "")
            artist_list = [a.strip() for a in artists_full.split(",") if a.strip()]
            if len(artist_list) > 2:
                artists_display = f"{artist_list[0]}, {artist_list[1]} +{len(artist_list) - 2}"
            else:
                artists_display = artists_full
            self.ArtistNameText.setText(artists_display)
            self.ArtistNameText.setToolTip(artists_full)
            self.AlbumText.setText(song_meta.get("album", ""))
            self.SongName.setText(song_meta.get("title", ""))
            self.YearText.setText(song_meta.get("releaseDate", ""))

        self.MainSongName.setText(song_meta.get("title", "") + " - " + song_meta.get("artists", ""))
        # NOTE: Meta tags are written in add_song_META (after file exists), not here

    @pyqtSlot(dict)
    def add_song_META(self, song_meta):
        if self.AddMetaDataCheck.isChecked():
            meta_thread = WritingMetaTagsThread(song_meta, song_meta["file"])
            meta_thread.tags_success.connect(lambda x: self.statusMsg.setText(f"{x}"))
            self._active_threads.append(meta_thread)
            meta_thread.finished.connect(lambda: self._cleanup_thread(meta_thread))
            meta_thread.start()

    def _cleanup_thread(self, thread):
        """Remove finished thread from active list."""
        if thread in self._active_threads:
            self._active_threads.remove(thread)

    @pyqtSlot(str)
    def update_AlbumName(self, AlbumName):
        self.AlbumName.setText("Playlist Name : " + AlbumName)

    @pyqtSlot(int)
    def update_counter(self, count):
        total = 0
        if hasattr(self, "scraper_thread") and self.scraper_thread is not None:
            try:
                total = self.scraper_thread.scraper._total_tracks or 0
            except AttributeError:
                total = 0
        if total > 0:
            self.CounterLabel.setText(f"Songs downloaded {count} of {total}")
        else:
            self.CounterLabel.setText("Songs downloaded " + str(count))

    @pyqtSlot(int)
    def update_song_progress(self, progress):
        self.SongDownloadprogressBar.setValue(progress)
        self.SongDownloadprogress.setValue(progress)

    @pyqtSlot(int)
    def Reset_song_progress(self, progress):
        self.SongDownloadprogressBar.setValue(0)
        self.SongDownloadprogress.setValue(0)

    # DRAGGLESS INTERFACE
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.m_drag = True
            self.m_DragPosition = event.globalPos() - self.pos()
            event.accept()
            self.setCursor(QCursor(Qt.ClosedHandCursor))

    def mouseMoveEvent(self, QMouseEvent):
        try:
            if Qt.LeftButton and self.m_drag:
                self.move(QMouseEvent.globalPos() - self.m_DragPosition)
                QMouseEvent.accept()
        except AttributeError:
            pass

    def mouseReleaseEvent(self, QMouseEvent):
        self.m_drag = False
        self.setCursor(QCursor(Qt.ArrowCursor))

    def CloseSongInformation(self):
        self.animation = QPropertyAnimation(self.SONGINFORMATION, b"size")
        self.animation.setDuration(250)
        self.animation.setEndValue(QSize(0, 440))
        self.animation.setEasingCurve(QEasingCurve.InOutQuad)
        self.animation.start()

    def OpenSongInformation(self):
        self.animation = QPropertyAnimation(self.SONGINFORMATION, b"size")
        self.animation.setDuration(1000)
        self.animation.setEndValue(QSize(350, 440))
        self.animation.setEasingCurve(QEasingCurve.InOutQuad)
        self.animation.start()

    def show_preview(self, state):
        if state == 2:  # 2 corresponds to checked state
            self.preview_window = self.OpenSongInformation()
        else:
            self.CloseSongInformation()

    def exitprogram(self):
        sys.exit()

    def Linkedin(self):
        webbrowser.open("https://www.linkedin.com/in/sunny-patel-30b460204/")


# Main
if __name__ == "__main__":
    app = QApplication(sys.argv)
    Screen = MainWindow()
    Screen.setFixedHeight(500)
    Screen.setFixedWidth(750)
    Screen.setWindowFlags(Qt.FramelessWindowHint)
    Screen.setAttribute(Qt.WA_TranslucentBackground)
    Screen.show()
    sys.exit(app.exec())
