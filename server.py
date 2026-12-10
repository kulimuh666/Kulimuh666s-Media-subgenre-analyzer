"""
VDJ Subgenre Analyzer – Backend Server (server.py)
===================================================
HTTP API Server auf Port 8765 für die VDJ-Analyse.

Endpunkte:
    GET  /api/config          - Konfiguration lesen
    POST /api/config          - Konfiguration schreiben
    GET  /api/files?dir=X     - Audio-Dateien auflisten
    POST /api/analyze         - Analyse starten (optional mit resume)
    GET  /api/log             - Log-Inhalte lesen
    GET  /api/status          - Status + Fortschritt

State-Saving: state.json alle 30 Sekunden automatisch.
Crash-Resilienz: state.json wird beim Start geladen, Fortsetzung angeboten.
Logging: Alle API-Aufrufe in analyze.log.
"""

from __future__ import annotations

import json
import logging
import os
import re
import io
import zipfile
import tarfile
import ctypes
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse, parse_qs

# ── Pfade ────────────────────────────────────────────────────────────────

PLUGIN_DIR = Path(__file__).resolve().parent
import llm_local
CONFIG_PATH = PLUGIN_DIR / "config.json"
STATE_PATH = PLUGIN_DIR / "state.json"
LOG_PATH = PLUGIN_DIR / "analyze.log"
SERVER_PORT = 8765

# ── Logging Setup ────────────────────────────────────────────────────────

def _setup_logger() -> logging.Logger:
    logger = logging.getLogger("vdj_server")
    if logger.handlers:
        return logger
    PLUGIN_DIR.mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(LOG_PATH, mode="a", encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s | %(levelname)-8s | %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.setLevel(logging.DEBUG)
    return logger

logger = _setup_logger()


# ── Config Manager (inline, from config_manager.py) ─────────────────────

# ── Tag Mapping ────────────────────────────────────────────────────
# Standard ID3v2 frames that may be used for subgenres / instruments.
# Order here controls the settings dropdown; custom tags use TXXX.
TAG_OPTIONS = [
    ("composer", "TCOM", "Composer"),
    ("genre", "TCON", "Genre"),
    ("artist", "TPE1", "Artist"),
    ("albumartist", "TPE2", "Album Artist"),
    ("conductor", "TPE3", "Conductor"),
    ("title", "TIT2", "Title"),
    ("group", "TIT1", "Gruppierung / Werk"),
    ("album", "TALB", "Album"),
    ("custom", "TXXX", "Eigener Tag (TXXX)"),
]
TAG_KEYS = {k for k, _, _ in TAG_OPTIONS}
TAG_FRAME_MAP = {k: f for k, f, _ in TAG_OPTIONS if k != "custom"}

# M4A has no arbitrary text frame; map standard keys to iTunes-style keys.
M4A_TAG_KEYS = {
    "composer": "\xa9wrt",
    "genre": "\xa9gen",
    "artist": "\xa9ART",
    "albumartist": "aART",
    "title": "\xa9nam",
    "album": "\xa9alb",
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "hermes_url": "http://127.0.0.1:8642/v1/chat/completions",
    "api_key": "",
    "workers": 1,
    "target_dir": "",
    "dry_run": False,
    "limit": None,
    "timeout": 1800,
    "analyze_mode": "web",
    "audio_model": "effnet",
    "llm_backend": "hermes",
    "summarize": False,
    "python_path": "",
    "subgenre_tag": "composer",
    "subgenre_tag_custom": "",
    "instrument_tag": "albumartist",
    "instrument_tag_custom": "",
    "instrument_ignore": "Bass, Synthesizer, Drums",
}

_config_lock = threading.Lock()


def _load_config_raw(path: Path | None = None) -> Dict[str, Any]:
    cfg_path = path or CONFIG_PATH
    if not cfg_path.exists():
        return dict(DEFAULT_CONFIG)
    with open(cfg_path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    merged = {**DEFAULT_CONFIG, **raw}
    merged["workers"] = int(merged.get("workers", DEFAULT_CONFIG["workers"]))
    merged["dry_run"] = bool(merged.get("dry_run", DEFAULT_CONFIG["dry_run"]))
    if merged.get("limit") is not None:
        merged["limit"] = int(merged["limit"])
    raw_timeout = merged.get("timeout", 1800)
    try:
        merged["timeout"] = int(raw_timeout)
    except (TypeError, ValueError):
        merged["timeout"] = 1800
    if merged.get("analyze_mode") not in ("web", "direct", "audio"):
        merged["analyze_mode"] = "web"
    if merged.get("audio_model") not in ("effnet", "maest", "both"):
        merged["audio_model"] = "effnet"
    if merged.get("subgenre_tag") not in TAG_KEYS:
        merged["subgenre_tag"] = "composer"
    if merged.get("instrument_tag") not in TAG_KEYS:
        merged["instrument_tag"] = "albumartist"
    merged["subgenre_tag_custom"] = str(merged.get("subgenre_tag_custom") or "").strip()[:64]
    merged["instrument_tag_custom"] = str(merged.get("instrument_tag_custom") or "").strip()[:64]
    merged["instrument_ignore"] = str(merged.get("instrument_ignore") or "").strip()[:400]
    if merged.get("llm_backend") not in ("hermes", "local"):
        merged["llm_backend"] = "hermes"
    merged["summarize"] = bool(merged.get("summarize", False))
    return merged


def _save_config_raw(cfg: Dict[str, Any], path: Path | None = None) -> None:
    cfg_path = path or CONFIG_PATH
    tmp = cfg_path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
    tmp.replace(cfg_path)


def load_config() -> Dict[str, Any]:
    with _config_lock:
        return _load_config_raw()


def save_config(cfg: Dict[str, Any]) -> None:
    with _config_lock:
        _save_config_raw(cfg)


# ── State Manager (inline, from state_manager.py) ───────────────────────

_state_lock = threading.Lock()
_state_io_lock = threading.Lock()
_auto_save_timer: Optional[threading.Timer] = None
_auto_save_running = False
_state_data: Dict[str, Any] = {
    "last_update": "",
    "total_files": 0,
    "completed": 0,
    "tracks": [],
}


def _ensure_dir(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_state() -> Dict[str, Any]:
    with _state_lock:
        if not STATE_PATH.exists():
            return get_state_copy()
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            global _state_data
            _state_data = {**_state_data, **raw}
        except (json.JSONDecodeError, KeyError):
            pass
    return get_state_copy()


def save_state() -> Path:
    """Write state.json. A locked file must not kill the analysis thread."""
    with _state_lock:
        _state_data["last_update"] = datetime.now(timezone.utc).isoformat()
        data_to_write = dict(_state_data)
    payload = json.dumps(data_to_write, indent=2, ensure_ascii=False)
    tmp = STATE_PATH.with_name(f".state.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with _state_io_lock:
            tmp.write_text(payload, encoding="utf-8")
            last_err: Optional[BaseException] = None
            for attempt in range(6):
                try:
                    tmp.replace(STATE_PATH)
                    return STATE_PATH
                except PermissionError as exc:
                    last_err = exc
                    time.sleep(0.05 * (attempt + 1))
            logger.warning("state.json gesperrt (%s), Lauf geht weiter", last_err)
            return STATE_PATH
    except OSError as exc:
        logger.warning("state.json nicht geschrieben (%s), Lauf geht weiter", exc)
        return STATE_PATH
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def get_state_copy() -> Dict[str, Any]:
    with _state_lock:
        return dict(_state_data)


def start_auto_save() -> None:
    global _auto_save_running, _auto_save_timer
    if _auto_save_running:
        return
    _auto_save_running = True
    _schedule_next_save()


def stop_auto_save() -> None:
    global _auto_save_running, _auto_save_timer
    _auto_save_running = False
    if _auto_save_timer is not None:
        _auto_save_timer.cancel()
        _auto_save_timer = None


def _schedule_next_save() -> None:
    if not _auto_save_running:
        return
    _auto_save_timer = threading.Timer(30, _auto_save_tick)
    _auto_save_timer.daemon = True
    _auto_save_timer.start()


def _auto_save_tick() -> None:
    if not _auto_save_running:
        return
    try:
        save_state()
    except Exception:
        pass
    finally:
        _schedule_next_save()


# ── Track helpers (inline, from state_manager.py) ───────────────────────

def add_track(filepath: str) -> Dict[str, Any]:
    with _state_lock:
        for t in _state_data["tracks"]:
            if t.get("filepath") == filepath:
                return dict(t)
        track = {
            "filepath": filepath,
            "status": "pending",
            "subgenres": "",
            "genre": "",
            "jahr": 0,
            "error": "",
        }
        _state_data["tracks"].append(track)
        _update_counters()
        return dict(track)


def update_track(filepath: str, **fields: Any) -> Optional[Dict[str, Any]]:
    with _state_lock:
        for t in _state_data["tracks"]:
            if t.get("filepath") == filepath:
                for k, v in fields.items():
                    if k in ("status", "subgenres", "genre", "jahr", "error", "artist", "title", "user1"):
                        t[k] = v
                _update_counters()
                return dict(t)
        return None


def set_status(filepath: str, status: str, **extra: Any) -> Optional[Dict[str, Any]]:
    valid = ("pending", "analyzing", "success", "error", "skipped", "unverified", "unsupported", "keygen")
    if status not in valid:
        raise ValueError(f"Invalid status {status!r}")
    with _state_lock:
        for t in _state_data["tracks"]:
            if t.get("filepath") == filepath:
                t["status"] = status
                for k, v in extra.items():
                    if k in ("subgenres", "genre", "jahr", "error", "artist", "title", "user1"):
                        t[k] = v
                _update_counters()
                return dict(t)
        return None


def _update_counters() -> None:
    tracks = _state_data.get("tracks", [])
    _state_data["total_files"] = len(tracks)
    _state_data["completed"] = sum(1 for t in tracks if t.get("status") == "success")


# ── Audio file discovery (from direct_analyzer.py logic) ────────────────

SUPPORTED_EXTENSIONS = {'.mp3', '.flac', '.m4a', '.mp4', '.aac', '.ogg', '.opus', '.mkv', '.webm'}
VIDEO_EXTS = {'.mp4', '.mkv', '.webm'}
MATROSKA_EXTS = {'.mkv', '.webm'}
# YouTube/Stacher schreibt die Kategorie ins Genre. Das ist kein Musik-Genre
# und darf Video nicht aus der Query oder aus "Neue Daten laden" werfen.
YOUTUBE_CATEGORIES = {
    "film & animation", "autos & vehicles", "music", "pets & animals", "sports",
    "short movies", "travel & events", "gaming", "videoblogging", "people & blogs",
    "comedy", "entertainment", "news & politics", "howto & style", "education",
    "science & technology", "nonprofits & activism", "movies", "anime/animation",
    "action/adventure", "classics", "documentary", "drama", "family", "foreign",
    "horror", "sci-fi/fantasy", "thriller", "shorts", "shows", "trailers",
}
MATROSKA_KEYS = {
    "composer": "composer",
    "genre": "genre",
    "artist": "artist",
    "albumartist": "album_artist",
    "conductor": "conductor",
    "title": "title",
    "group": "grouping",
    "album": "album",
}


def _ff_bin(name: str) -> str:
    """Find ffmpeg/ffprobe: bundled tools/ folder first, then PATH, then Hermes tools."""
    bundled_root = PLUGIN_DIR / "tools" / "ffmpeg"
    if bundled_root.is_dir():
        matches = sorted(bundled_root.rglob(f"{name}.exe"))
        if matches:
            return str(matches[0])
    found = shutil.which(name) or shutil.which(f"{name}.exe")
    if found:
        return found
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "tools"
    if root.is_dir():
        matches = sorted(root.glob(f"ffmpeg*/bin/{name}.exe"))
        if matches:
            return str(matches[-1])
    return ""


def _youtube_category(genre: str) -> bool:
    return (genre or "").strip().casefold() in YOUTUBE_CATEGORIES


def _blank_youtube_genre(tags: dict, suffix: str) -> None:
    if suffix in VIDEO_EXTS and _youtube_category(tags.get("genre", "")):
        tags["genre"] = ""


def _probe_tags(path: Path, timeout: float = 30) -> dict:
    exe = _ff_bin("ffprobe")
    if not exe:
        return {}
    try:
        proc = subprocess.run(
            [exe, "-v", "error", "-show_entries", "format_tags", "-of", "json", str(path)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        raw = (json.loads(proc.stdout or "{}").get("format") or {}).get("tags") or {}
    except Exception as exc:
        logger.warning(f"ffprobe {path.name}: {exc}")
        return {}
    return {str(k).lower(): str(v).strip() for k, v in raw.items() if v is not None}


def _tag_value(tags: dict, *names: str) -> str:
    for name in names:
        val = tags.get(name.lower())
        if val:
            return val
    return ""


def _write_matroska_meta(path: Path, updates: dict) -> tuple:
    """Write MKV metadata using mkvpropedit to preserve tag structure."""
    mkvextract = _find_mkvtoolnix("mkvextract.exe")
    mkvpropedit = _find_mkvtoolnix("mkvpropedit.exe")
    if not mkvextract or not mkvpropedit:
        return False, "MKVToolNix fehlt (mkvextract/mkvpropedit)"
    
    tags_xml = path.with_suffix('.tags.xml')
    try:
        # Extract current tags
        proc = subprocess.run([mkvextract, str(path), "tags", str(tags_xml)], 
                            capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            return False, f"mkvextract failed: {proc.stderr}"
        
        # Parse existing tags
        import xml.etree.ElementTree as ET
        tree = ET.parse(tags_xml)
        root = tree.getroot()
        
        # Apply updates
        for key, value in updates.items():
            key_upper = key.upper()
            found = False
            for tag in root.findall('.//Tag'):
                for simple in tag.findall('Simple'):
                    name_elem = simple.find('Name')
                    if name_elem is not None and name_elem.text == key_upper:
                        string_elem = simple.find('String')
                        if string_elem is not None:
                            string_elem.text = str(value)
                        found = True
                        break
                if found:
                    break
            
            if not found:
                # Create new tag at track level (TargetTypeValue 30)
                new_tag = ET.SubElement(root, 'Tag')
                targets = ET.SubElement(new_tag, 'Targets')
                ttv = ET.SubElement(targets, 'TargetTypeValue')
                ttv.text = '30'
                simple = ET.SubElement(new_tag, 'Simple')
                name = ET.SubElement(simple, 'Name')
                name.text = key_upper
                string = ET.SubElement(simple, 'String')
                string.text = str(value)
        
        # Write merged tags
        tree.write(tags_xml, encoding='utf-8', xml_declaration=True)
        
        # Apply tags using mkvpropedit
        proc = subprocess.run([mkvpropedit, str(path), "--tags", f"all:{tags_xml}"], 
                            capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            return False, f"mkvpropedit failed: {proc.stderr}"
        
        return True, None
    except Exception as exc:
        return False, str(exc)
    finally:
        tags_xml.unlink(missing_ok=True)


def _find_mkvtoolnix(name: str) -> str:
    """Find MKVToolNix executable: bundled tools/ folder first, then install, then PATH."""
    bundled_root = PLUGIN_DIR / "tools" / "mkvtoolnix"
    if bundled_root.is_dir():
        matches = sorted(bundled_root.rglob(name))
        if matches:
            return str(matches[0])
    pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    exe = pf / "MKVToolNix" / name
    if exe.is_file():
        return str(exe)
    found = shutil.which(name)
    if found:
        return found
    return ""


def list_audio_paths(root_dir: str) -> List[str]:
    """Find audio files without reading tags."""
    root_path = Path(root_dir)
    if not root_path.exists():
        return []
    found = []
    for ext in SUPPORTED_EXTENSIONS:
        found.extend(str(p) for p in root_path.rglob(f'*{ext}'))
    found.sort()
    return found


def iter_audio_paths(root_dir: str):
    """One walk, no tag reads. Caller stops early; do not sort the whole tree first."""
    root_path = Path(root_dir)
    if not root_path.exists():
        return
    if root_path.is_file():
        if root_path.suffix.lower() in SUPPORTED_EXTENSIONS:
            yield str(root_path)
        return
    for dirpath, dirnames, filenames in os.walk(root_path):
        dirnames.sort()
        filenames.sort()
        for name in filenames:
            if Path(name).suffix.lower() in SUPPORTED_EXTENSIONS:
                yield str(Path(dirpath) / name)


def find_audio_files(root_dir: str) -> List[str]:
    """Recursively find audio files, shortest genre tag first (empty first)."""
    root_path = Path(root_dir)
    if not root_path.exists():
        return []

    audio_files = []
    for ext in SUPPORTED_EXTENSIONS:
        audio_files.extend(root_path.rglob(f'*{ext}'))

    ranked = []
    for p in audio_files:
        try:
            genre_len = len(read_tags(str(p)).get('genre', '') or '')
        except Exception:
            genre_len = 0
        ranked.append((genre_len, str(p)))

    ranked.sort(key=lambda item: (item[0], item[1]))
    return [path for _, path in ranked]


def tag_support(filepath: str) -> Optional[str]:
    """Return why this file cannot be tagged, or None if it can. Checked before Hermes."""
    suffix = Path(filepath).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        return f"Format {suffix or 'ohne Endung'} wird nicht unterstützt"
    if suffix in MATROSKA_EXTS:
        if not _ff_bin("ffprobe") or not _ff_bin("ffmpeg"):
            return "ffmpeg/ffprobe fehlt, MKV/WebM kann nicht gelesen werden — in den Einstellungen ffmpeg laden"
        return None
    if not mutagen_ready():
        return "mutagen not available"
    try:
        if suffix == '.mp3' and MP3:
            MP3(filepath, ID3=EasyID3)
        elif suffix == '.flac' and FLAC:
            FLAC(filepath)
        elif suffix in ('.m4a', '.aac', '.mp4') and M4A:
            M4A(filepath)
        elif suffix == '.ogg' and OggVorbis:
            OggVorbis(filepath)
        elif suffix == '.opus' and OggOpus:
            OggOpus(filepath)
        else:
            return f"Format {suffix} wird nicht unterstützt"
    except Exception as exc:
        return f"{suffix} kann nicht geöffnet werden: {exc}"
    return None


def is_keygen(filepath: str) -> bool:
    return 'keygen' in filepath.lower()


# ── Tag reading (from direct_analyzer.py) ───────────────────────────────

def ensure_mutagen() -> bool:
    """Import mutagen, install it with this interpreter if it is missing."""
    try:
        import mutagen  # noqa: F401
        print(f"mutagen {mutagen.version_string} OK")
        return True
    except ImportError:
        print("mutagen fehlt, installiere...")
        rc = subprocess.call([sys.executable, "-m", "pip", "install", "mutagen"])
        if rc != 0:
            print("mutagen Installation fehlgeschlagen")
            return False
        import mutagen  # noqa: F401
        print(f"mutagen {mutagen.version_string} installiert")
        return True


def _load_mutagen() -> None:
    global EasyID3, MP3, FLAC, M4A, OggVorbis, OggOpus
    if not ensure_mutagen():
        EasyID3 = MP3 = FLAC = M4A = OggVorbis = OggOpus = None
        return
    from mutagen.easyid3 import EasyID3 as _EasyID3
    from mutagen.mp3 import MP3 as _MP3
    from mutagen.flac import FLAC as _FLAC
    from mutagen.mp4 import MP4 as _MP4
    from mutagen.oggvorbis import OggVorbis as _OggVorbis
    from mutagen.oggopus import OggOpus as _OggOpus
    EasyID3, MP3, FLAC, M4A, OggVorbis, OggOpus = (
        _EasyID3, _MP3, _FLAC, _MP4, _OggVorbis, _OggOpus,
    )


_load_mutagen()


def mutagen_ready() -> bool:
    """Reload mutagen if this process started before it was installed."""
    if EasyID3 is not None:
        return True
    _load_mutagen()
    return EasyID3 is not None


def read_tags(filepath: str, probe_timeout: float = 30) -> Dict[str, Any]:
    """Read tags from audio file."""
    tags = {
        'genre': '',
        'artist': '',
        'title': '',
        'composer': '',
        'date': '',
        'user1': '',
        'albumartist': '',
        'filename': Path(filepath).name,
        'filepath': filepath,
    }

    if not mutagen_ready() and Path(filepath).suffix.lower() not in MATROSKA_EXTS:
        return tags

    try:
        p = Path(filepath)
        suffix = p.suffix.lower()

        audio = None
        if suffix in MATROSKA_EXTS:
            probed = _probe_tags(p, timeout=probe_timeout)
            tags["title"] = _tag_value(probed, "title")
            tags["artist"] = _tag_value(probed, "artist")
            tags["genre"] = _tag_value(probed, "genre")
            tags["date"] = _tag_value(probed, "date", "year")
            tags["composer"] = _tag_value(probed, "composer")
        elif suffix == '.mp3' and MP3:
            audio = MP3(str(p), ID3=EasyID3)
        elif suffix == '.flac' and FLAC:
            audio = FLAC(str(p))
        elif suffix in ('.m4a', '.aac', '.mp4') and M4A:
            audio = M4A(str(p))
        elif suffix == '.ogg' and OggVorbis:
            audio = OggVorbis(str(p))
        elif suffix == '.opus' and OggOpus:
            audio = OggOpus(str(p))

        if not audio and suffix not in MATROSKA_EXTS:
            _blank_youtube_genre(tags, suffix)
            return tags

        if audio:
            key_map = {
                'genre': '\xa9gen',
                'artist': '\xa9ART',
                'title': '\xa9nam',
                'composer': '\xa9wrt',
                'date': '\xa9day',
            } if suffix in ('.m4a', '.aac', '.mp4') else {}

            for key in ('genre', 'artist', 'title', 'composer', 'date'):
                try:
                    stored = key_map.get(key, key)
                    val = str(audio.get(stored, [''])[0] or '')
                    tags[key] = val
                except (IndexError, KeyError, TypeError):
                    pass

        if audio and suffix == '.mp3' and not (tags['artist'] and tags['title']):
            try:
                from mutagen.id3 import ID3
                raw = ID3(str(p))
                if not tags['artist']:
                    frame = raw.get('TPE1') or raw.get('TPE2')
                    tags['artist'] = str(frame.text[0]).strip() if frame and frame.text else ''
                if not tags['title']:
                    frame = raw.get('TIT2')
                    tags['title'] = str(frame.text[0]).strip() if frame and frame.text else ''
            except Exception:
                pass
        elif audio and suffix in ('.flac', '.ogg', '.opus') and not (tags['artist'] and tags['title']):
            if not tags['artist']:
                tags['artist'] = str(audio.get('ARTIST', audio.get('albumartist', ['']) or [''])[0] or '')
            if not tags['title']:
                tags['title'] = str(audio.get('TITLE', [''])[0] or '')

    except Exception as e:
        logger.warning(f"read_tags error for {filepath}: {e}")

    user1, album = read_extra_tags(filepath)
    tags['user1'] = user1
    tags['albumartist'] = album
    tags['composer'] = read_configured_tag(filepath, "subgenre") or tags.get("composer", "")
    _blank_youtube_genre(tags, Path(filepath).suffix.lower())
    return tags


# ── Hermes API call (from direct_analyzer.py) ───────────────────────────

HERMES_URL = "http://127.0.0.1:8642/v1/chat/completions"
API_KEY = ""


def send_to_hermes(tags: Dict[str, Any], mode: Optional[str] = None, backend: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Send track info to Hermes API and parse JSON response."""
    prompt = (
        f"Du bist ein Musik-Experte für DJ-Software. Analysiere diesen Track.\n\n"
        f"**Künstler:** {tags['artist']}\n"
        f"**Titel:** {tags['title']}\n"
        f"**Genre (eingetragen):** {tags.get('genre', 'N/A')}\n"
        f"**Komponist (bereits gesetzt):** {tags.get('composer', 'N/A')}\n"
        f"**Dateiname:** {tags['filename']}\n"
        f"**Ordnerpfad:** {tags.get('filepath', '')}\n\n"
    )
    cfg = load_config()
    mode = mode or active_mode()
    if mode == "direct":
        prompt += (
            "Analysiere nur mit den Angaben oben. Keine Websuche, keine Tools. "
            "Schätze die Subgenres aus Dateiname, Ordner und Tags.\n\n"
            "Regeln:\n"
            "- subgenres = Stile, die aus Dateiname, Ordner oder vorhandenen Tags hervorgehen.\n"
            "- einordnung = deine eigene DJ-Einordnung, mehrere mit \"/\" vom gröbsten zum feinsten.\n"
            "- Keinen Stil wiederholen. Psytrance statt Psychedelic Trance. "
            "Nur den genaueren Stil, zum Beispiel Peak Time Techno/Driving Techno.\n"
            "- Jahr nur wenn es in den Angaben steht, sonst null.\n\n"
            "Antwort NUR als JSON ohne Markdown:\n"
            '{"subgenres": "Stil1 / Stil2", "einordnung": "Stil1 / Stil2", "jahr": YYYY oder null}'
        )
    else:
        prompt += (
            "Suche zuerst: nutze Websuche und die Skills music-track-lookup und "
            "song-request, bevor du antwortest. Verlass dich nicht nur auf dein Gedächtnis.\n\n"
            "Regeln, strikt einhalten:\n"
        f"- Verwende NUR Informationen, die du zu genau diesem Track belegen kannst "
        f"(Veröffentlichung, Label, Release-Liste, eigene sichere Kenntnis).\n"
        f"- Dateiname und Ordnerpfad sind Quellen zur Identifikation. "
        f"Künstler, Titel, Remixer, Label, Album und Jahr stehen oft im Dateinamen. "
        f"Ein übergeordneter Ordner ist oft der Künstler oder das Album, "
        f"nicht nur ein Ablageort. Nutze beides für die Suche.\n"
        f"- Zwei Felder, strikt getrennt:\n"
        f"  subgenres = nur Stile, für die du eine Quelle gefunden hast "
        f"(Tag, Label-Angabe, Release-Beschreibung).\n"
        f"  einordnung = deine eigene stilistische Einordnung als DJ: alle Subgenres, "
        f"die zu diesem Track und zum Remixer passen, auch ohne einzelne Quelle. "
        f"Mehrere mit \"/\" trennen, vom gröbsten zum feinsten. "
        f"Keinen Stil wiederholen, der schon in subgenres oder einordnung steht. "
        f"Psytrance ist die Kurzform von Psychedelic Trance. Nur Psytrance schreiben, nicht beide. "
        f"Wenn ein genauerer Stil einen kürzeren schon enthält, nur den genaueren schreiben, "
        f"zum Beispiel Peak Time Techno/Driving Techno, nicht zusätzlich Techno, Peak Time oder Driving.\n"
        f"- Das Jahr nur angeben, wenn das Erscheinungsjahr dieses Tracks belegt ist. "
        f"Sonst null. Kein ungefähres Jahr, kein Jahrzehnt.\n"
        f"- Wenn du nichts belegen kannst, setze subgenres auf \"\" und jahr auf null.\n\n"
        f"Antwort NUR als JSON ohne Markdown:\n"
        f'{{\n  "subgenres": "belegt1 / belegt2",\n  "einordnung": "Stil1 / Stil2",\n  "jahr": YYYY oder null\n}}'
    )

    cfg = load_config()
    mode = mode or active_mode()
    if backend is None:
        backend = cfg.get("llm_backend") or "hermes"
    local = mode == "direct" and backend == "local"
    url = "http://127.0.0.1:8081/v1/chat/completions" if local else cfg.get("hermes_url", HERMES_URL)
    key = "local" if local else (cfg.get("api_key", API_KEY) or API_KEY)
    model_name = "analyzer" if local else "hermes-agent"
    try:
        timeout = int(cfg.get("timeout", 1800))
    except (TypeError, ValueError):
        timeout = 1800
    if timeout <= 0:
        timeout = None
    if mode == "direct":
        system = "Du bist ein Musik-Experte. Antworte NUR als JSON. Keine Tools, keine Websuche."
        max_tokens = 600
    else:
        system = "Du bist ein Musik-Experte für DJ-Software. Antworte NUR als JSON. Nenne alle belegbaren Subgenres, erfinde aber keine."
        max_tokens = 8000

    payload = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt}
        ],
        "temperature": 0.0,
        "max_tokens": max_tokens,
    }

    max_retries = 3
    for attempt in range(max_retries):
        result_text = ""
        try:
            data = json.dumps(payload).encode('utf-8')
            req = urllib.request.Request(
                url,
                data=data,
                headers={
                    'Content-Type': 'application/json',
                    'Authorization': f'Bearer {key}',
                    'User-Agent': 'VDJ-Server/1.0',
                },
                method='POST',
            )

            http_status = 0
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                result_text = resp.read().decode('utf-8')
                http_status = resp.status

            # Log API call
            logger.info(
                f"HERMES_REQ | mode={mode} timeout={timeout} | URL={url} | REQ={json.dumps(payload, ensure_ascii=False)[:500]}"
            )
            logger.info(f"HERMES_RESP | HTTP {http_status} | RESP={result_text[:800]}")

            parsed = json.loads(result_text)
            if 'choices' in parsed:
                message = parsed['choices'][0].get('message') or {}
                content = message.get('content') or ''
                finish = parsed['choices'][0].get('finish_reason')
                hermes_meta = parsed.get('hermes') or {}
                logger.info(
                    f"HERMES_CONTENT | finish={finish} | error_code={hermes_meta.get('error_code')} | "
                    f"len={len(content)} | {content[:800]}"
                )
            else:
                logger.warning(f"No choices in API response: {result_text[:800]}")
                return None

            # Strip markdown code blocks
            if '```json' in content:
                content = content.split('```json')[1].split('```')[0]
            elif '```' in content:
                content = content.split('```')[1].split('```')[0]

            return json.loads(content)

        except urllib.error.HTTPError as e:
            if e.code == 409 and attempt < max_retries - 1:
                wait_time = (attempt + 1) * 5
                logger.info(f"HTTP 409 Conflict, retry in {wait_time}s")
                time.sleep(wait_time)
            else:
                logger.error(f"HTTP error {e.code}: {e.reason}")
                return None
        except urllib.error.URLError as e:
            logger.error(f"Hermes connection failed: {e.reason}")
            return None
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON from Hermes: {e} | snippet={result_text[:800]}")
            return None
        except Exception as e:
            logger.error(f"Error in Hermes request: {e}")
            return None

    return None


# ── Subgenre write (from direct_analyzer.py) ────────────────────────────

SHORT_TAGS = {
    "psytrance": "Psytrance",
    "psy trance": "Psytrance",
    "psychedelic trance": "Psytrance",
}


def join_tags(*chunks: str) -> str:
    """Join style tags and drop duplicates. Hyphen and space count as the same tag.
    Psytrance is the short form of Psychedelic Trance. A shorter tag is dropped
    when a longer one already contains all of its words, so Techno/Peak Time/Driving
    collapse into Peak Time Techno/Driving Techno.
    """
    items = []
    seen = set()
    for chunk in chunks:
        for part in str(chunk or "").replace(";", "/").split("/"):
            label = part.strip()
            if not label:
                continue
            key = " ".join(label.casefold().replace("-", " ").replace("_", " ").split())
            short = SHORT_TAGS.get(key)
            if short:
                key = "psytrance"
                label = short
            if key in seen:
                continue
            seen.add(key)
            items.append((label, tuple(key.split())))
    kept = []
    for label, words in items:
        if any(set(words) < set(other) for _, other in items):
            continue
        kept.append(label)
    return " / ".join(kept)


def write_subgenre_tag(filepath: str, subgenres: str) -> tuple[bool, Optional[str]]:
    """Write subgenres to the configured subgenre tag of the file."""
    return write_configured_tag(filepath, join_tags(subgenres), "subgenre")


def write_year_tag(filepath: str, year: Any) -> tuple[bool, Optional[str]]:
    """Write the release year only when the date tag is empty."""
    year_str = str(year).strip() if year else ""
    if not year_str.isdigit() or not (1900 <= int(year_str) <= 2100):
        return False, f"invalid year: {year}"

    try:
        p = Path(filepath)
        suffix = p.suffix.lower()

        if suffix in MATROSKA_EXTS:
            existing = _tag_value(_probe_tags(p), "date", "year")
            if existing:
                return False, "year already set"
            return _write_matroska_meta(p, {"date": year_str})

        if suffix == '.mp3':
            from mutagen.id3 import ID3, ID3NoHeaderError, TDRC
            try:
                tags = ID3(str(p))
            except ID3NoHeaderError:
                tags = ID3()
            if tags.getall('TDRC') or tags.getall('TYER'):
                return False, "year already set"
            tags.add(TDRC(encoding=3, text=[year_str]))
            tags.save(str(p))
            return True, None

        if suffix == '.flac' and FLAC:
            audio = FLAC(str(p))
            if audio.get('date') and str(audio.get('date')[0]).strip():
                return False, "year already set"
            audio['date'] = year_str
            audio.save()
            return True, None

        if suffix in ('.m4a', '.aac', '.mp4') and M4A:
            audio = M4A(str(p))
            existing = audio.tags.get('\xa9day') if audio.tags else None
            if existing and str(existing[0]).strip():
                return False, "year already set"
            audio['\xa9day'] = year_str
            audio.save()
            return True, None

        if suffix == '.ogg' and OggVorbis:
            audio = OggVorbis(str(p))
        elif suffix == '.opus' and OggOpus:
            audio = OggOpus(str(p))
        else:
            return False, "unsupported format for year"

        if audio.get('date') and str(audio.get('date')[0]).strip():
            return False, "year already set"
        audio['date'] = year_str
        audio.save()
        return True, None

    except Exception as e:
        logger.error(f"write_year_tag error for {filepath}: {e}")
        return False, str(e)


def write_genre_tag(filepath: str, genre: str) -> tuple[bool, Optional[str]]:
    """Overwrite the genre tag with the given subgenre string."""
    try:
        p = Path(filepath)
        suffix = p.suffix.lower()

        if suffix in MATROSKA_EXTS:
            return _write_matroska_meta(p, {"genre": genre})

        if suffix == '.mp3':
            from mutagen.id3 import ID3, ID3NoHeaderError, TCON
            try:
                tags = ID3(str(p))
            except ID3NoHeaderError:
                tags = ID3()
            tags.delall('TCON')
            tags.add(TCON(encoding=3, text=[genre]))
            tags.save(str(p))
            return True, None

        if suffix == '.flac' and FLAC:
            audio = FLAC(str(p))
        elif suffix in ('.m4a', '.aac', '.mp4') and M4A:
            audio = M4A(str(p))
            audio['\xa9gen'] = genre
            audio.save()
            return True, None
        elif suffix == '.ogg' and OggVorbis:
            audio = OggVorbis(str(p))
        elif suffix == '.opus' and OggOpus:
            audio = OggOpus(str(p))
        else:
            return False, "unsupported format"

        audio['genre'] = genre
        audio.save()
        return True, None

    except Exception as e:
        logger.error(f"write_genre_tag error for {filepath}: {e}")
        return False, str(e)


# ── Configured subgenre / instrument tags ───────────────────────────────

def configured_tag(kind: str):
    """Return (key, custom_desc) for 'subgenre' or 'instrument'."""
    cfg = load_config()
    if kind == "subgenre":
        key = str(cfg.get("subgenre_tag") or "composer").strip()
        custom = str(cfg.get("subgenre_tag_custom") or "").strip()
    else:
        key = str(cfg.get("instrument_tag") or "albumartist").strip()
        custom = str(cfg.get("instrument_tag_custom") or "").strip()
    if key not in TAG_KEYS:
        key = "composer" if kind == "subgenre" else "albumartist"
    if key == "custom" and not custom:
        custom = "Subgenres" if kind == "subgenre" else "Instruments"
    return key, custom


def configured_tag_label(kind: str) -> str:
    key, custom = configured_tag(kind)
    if key == "custom":
        return f"TXXX – {custom}"
    for k, _, label in TAG_OPTIONS:
        if k == key:
            return f"{TAG_FRAME_MAP[k]} – {label}"
    return key


def read_configured_tag(filepath: str, kind: str) -> str:
    """Read the file's configured subgenre/instrument tag."""
    key, custom = configured_tag(kind)
    try:
        p = Path(filepath)
        suffix = p.suffix.lower()
        if suffix in MATROSKA_EXTS:
            probed = _probe_tags(p)
            if key == "custom":
                return _tag_value(probed, custom.lower(), custom)
            stored = MATROSKA_KEYS.get(key)
            if not stored:
                return ""
            return _tag_value(probed, stored, stored.replace("_", ""))
        if suffix == ".mp3" and MP3:
            if key == "custom":
                from mutagen.id3 import ID3, ID3NoHeaderError
                try:
                    raw = ID3(str(p))
                except ID3NoHeaderError:
                    return ""
                for frame in raw.getall("TXXX"):
                    if frame.desc == custom and frame.text:
                        return str(frame.text[0]).strip()
                return ""
            # Read via raw ID3 with the frame map (supports TIT1/TIT2/etc. uniformly);
            # EasyID3 does not know TIT1 and would silently return empty.
            try:
                from mutagen.id3 import ID3, ID3NoHeaderError
                try:
                    raw = ID3(str(p))
                except ID3NoHeaderError:
                    return ""
                frame_name = TAG_FRAME_MAP.get(key)
                if not frame_name:
                    return ""
                for frame in raw.getall(frame_name):
                    if frame.text:
                        return str(frame.text[0]).strip()
                return ""
            except Exception:
                return ""
        if suffix == ".flac" and FLAC:
            audio = FLAC(str(p))
            stored = custom if key == "custom" else key
            return str((audio.get(stored) or [""])[0] or "").strip()
        if suffix == ".ogg" and OggVorbis:
            audio = OggVorbis(str(p))
            stored = custom if key == "custom" else key
            return str((audio.get(stored) or [""])[0] or "").strip()
        if suffix == ".opus" and OggOpus:
            audio = OggOpus(str(p))
            stored = custom if key == "custom" else key
            return str((audio.get(stored) or [""])[0] or "").strip()
        if suffix in (".m4a", ".aac", ".mp4") and M4A:
            audio = M4A(str(p))
            if key == "custom":
                raw = audio.get("----:com.apple.iTunes:" + custom)
                if raw:
                    return str(raw[0].decode("utf-8", "replace") if isinstance(raw[0], bytes) else raw[0]).strip()
                return ""
            stored = M4A_TAG_KEYS.get(key)
            if not stored:
                return ""
            return str((audio.get(stored) or [""])[0] or "").strip()
        return ""
    except Exception as exc:
        logger.warning(f"read_configured_tag {filepath}: {exc}")
        return ""


def _norm_instrument(name: str) -> str:
    return "".join(ch for ch in str(name or "").lower() if ch.isalnum())


def filter_instrument_text(text: str) -> tuple[str, list[str]]:
    """Drop instrument names listed in instrument_ignore. Pencil edits do not call this."""
    skip = {
        _norm_instrument(part)
        for part in str(load_config().get("instrument_ignore") or "").split(",")
        if _norm_instrument(part)
    }
    parts = [part.strip() for part in str(text or "").split(",") if part.strip()]
    if not skip:
        return ", ".join(parts), []
    kept, dropped = [], []
    for part in parts:
        if _norm_instrument(part) in skip:
            dropped.append(part)
        else:
            kept.append(part)
    return ", ".join(kept), dropped


def write_configured_tag(filepath: str, text: str, kind: str) -> tuple[bool, Optional[str]]:
    """Write subgenres or instruments to the configured tag of the file."""
    key, custom = configured_tag(kind)
    text = str(text or "").strip()
    suffix = Path(filepath).suffix.lower()
    if suffix in MATROSKA_EXTS:
        stored = custom if key == "custom" else MATROSKA_KEYS.get(key)
        if not stored:
            return False, f"MKV/WebM unterstützt Tag {key} nicht"
        return _write_matroska_meta(Path(filepath), {stored: text})
    if not mutagen_ready():
        return False, "mutagen not available"
    try:
        p = Path(filepath)
        suffix = p.suffix.lower()
        if suffix == ".mp3":
            if key == "custom":
                from mutagen.id3 import ID3, ID3NoHeaderError, TXXX
                try:
                    try:
                        tags = ID3(str(p))
                    except ID3NoHeaderError:
                        tags = ID3()
                    tags.delall("TXXX:" + custom)
                    if text:
                        tags.add(TXXX(encoding=3, desc=custom, text=[text]))
                    tags.save(str(p))
                    return True, None
                except Exception as e:
                    return False, str(e)

            # Standard: try EasyID3 first, then raw ID3
            audio = None
            try:
                audio = MP3(str(p), ID3=EasyID3)
            except Exception:
                pass
            if not audio:
                try:
                    raw = MP3(str(p))
                    if not raw.tags:
                        raw.add_tags()
                    raw.save()
                    audio = MP3(str(p), ID3=EasyID3)
                except Exception:
                    pass
            if audio:
                try:
                    if text:
                        audio[key] = text
                    elif key in audio:
                        del audio[key]
                    audio.save()
                    return True, None
                except Exception:
                    audio = None
            if not audio:
                try:
                    import mutagen.id3 as id3_mod
                    from mutagen.id3 import ID3, ID3NoHeaderError
                    try:
                        tags = ID3(str(p))
                    except ID3NoHeaderError:
                        tags = ID3()
                    name = TAG_FRAME_MAP[key]
                    frame_cls = getattr(id3_mod, name)
                    tags.delall(name)
                    if text:
                        tags.add(frame_cls(encoding=3, text=[text]))
                    tags.save(str(p))
                    return True, None
                except Exception as e:
                    return False, str(e)
            return False, "All MP3 write strategies failed"
        if suffix == ".flac" and FLAC:
            try:
                audio = FLAC(str(p))
            except Exception:
                return False, "FLAC could not be opened"
        elif suffix == ".ogg" and OggVorbis:
            try:
                audio = OggVorbis(str(p))
            except Exception:
                return False, "OGG could not be opened"
        elif suffix == ".opus" and OggOpus:
            try:
                audio = OggOpus(str(p))
            except Exception:
                return False, "OPUS could not be opened"
        elif suffix in (".m4a", ".aac", ".mp4") and M4A:
            try:
                audio = M4A(str(p))
            except Exception:
                return False, "M4A/AAC could not be opened"
        else:
            return False, "Unsupported format"

        if suffix in (".m4a", ".aac", ".mp4"):
            if key == "custom":
                if text:
                    audio["----:com.apple.iTunes:" + custom] = [text.encode("utf-8")]
                else:
                    audio.pop("----:com.apple.iTunes:" + custom, None)
                audio.save()
                return True, None
            stored = M4A_TAG_KEYS.get(key)
            if not stored:
                return False, f"M4A unterstützt Tag {key} nicht"
        else:
            stored = custom if key == "custom" else key

        if text:
            audio[stored] = [text]
        else:
            audio.pop(stored, None)
        audio.save()
        return True, None
    except Exception as e:
        logger.error(f"write_configured_tag {filepath}: {e}")
        return False, str(e)


def read_extra_tags(filepath: str) -> tuple[str, str]:
    """User1 stays for legacy files; the instruments column reads the configured tag."""
    user1 = ""
    try:
        p = Path(filepath)
        suffix = p.suffix.lower()
        if suffix == ".mp3":
            from mutagen.id3 import ID3, ID3NoHeaderError
            try:
                raw = ID3(str(p))
            except ID3NoHeaderError:
                return "", ""
            frame = raw.get("TXXX:User1")
            if frame and frame.text:
                user1 = str(frame.text[0]).strip()
        elif suffix == ".flac" and FLAC:
            user1 = str((FLAC(str(p)).get("User1") or [""])[0] or "").strip()
        elif suffix in (".ogg",) and OggVorbis:
            user1 = str((OggVorbis(str(p)).get("User1") or [""])[0] or "").strip()
        elif suffix == ".opus" and OggOpus:
            user1 = str((OggOpus(str(p)).get("User1") or [""])[0] or "").strip()
        elif suffix in (".m4a", ".aac", ".mp4") and M4A:
            audio = M4A(str(p))
            raw = audio.get("----:com.apple.iTunes:User1")
            if raw:
                user1 = raw[0].decode("utf-8", "replace").strip()
        elif suffix in MATROSKA_EXTS:
            user1 = _tag_value(_probe_tags(p), "user1")
    except Exception as exc:
        logger.warning(f"read_extra_tags {filepath}: {exc}")
    return user1, read_configured_tag(filepath, "instrument")


def write_user1_tag(filepath: str, text: str) -> tuple[bool, Optional[str]]:
    try:
        p = Path(filepath)
        suffix = p.suffix.lower()
        if suffix == ".mp3":
            from mutagen.id3 import ID3, ID3NoHeaderError, TXXX
            try:
                tags = ID3(str(p))
            except ID3NoHeaderError:
                tags = ID3()
            tags.delall("TXXX:User1")
            if text:
                tags.add(TXXX(encoding=3, desc="User1", text=[text]))
            tags.save(str(p))
            return True, None
        if suffix == ".flac" and FLAC:
            audio = FLAC(str(p))
        elif suffix == ".ogg" and OggVorbis:
            audio = OggVorbis(str(p))
        elif suffix == ".opus" and OggOpus:
            audio = OggOpus(str(p))
        elif suffix in (".m4a", ".aac", ".mp4") and M4A:
            audio = M4A(str(p))
            if text:
                audio["----:com.apple.iTunes:User1"] = [text.encode("utf-8")]
            else:
                audio.pop("----:com.apple.iTunes:User1", None)
            audio.save()
            return True, None
        elif suffix in MATROSKA_EXTS:
            return _write_matroska_meta(p, {"user1": text})
        else:
            return False, "unsupported format"
        if text:
            audio["User1"] = [text]
        else:
            audio.pop("User1", None)
        audio.save()
        return True, None
    except Exception as exc:
        logger.error(f"write_user1_tag {filepath}: {exc}")
        return False, str(exc)


def _xml_attr(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def vdj_databases(filepath: str) -> list[Path]:
    found = []
    drive = Path(filepath).drive
    if drive:
        found.append(Path(drive + "\\VirtualDJ\\database.xml"))
    home = os.environ.get("USERPROFILE", "")
    if home:
        found.append(Path(home) / "Documents" / "VirtualDJ" / "database.xml")
    return [p for p in found if p.is_file()]


def write_vdj_user1(filepath: str, text: str) -> tuple[bool, Optional[str]]:
    """VirtualDJ liest User 1 nicht aus dem Datei-Tag, nur aus database.xml."""
    dbs = vdj_databases(filepath)
    if not dbs:
        return False, "keine VirtualDJ-Datenbank gefunden"
    p = Path(filepath)
    rel = str(p).split(":", 1)[-1].lstrip("\\/")
    needles = {rel, rel.replace("/", "\\"), str(p)}
    value = _xml_attr(text)
    wrote = 0
    locked = False
    for db in dbs:
        try:
            raw = db.read_text(encoding="utf-8")
        except PermissionError:
            locked = True
            continue
        except OSError as exc:
            logger.warning(f"vdj read {db}: {exc}")
            continue
        idx = -1
        for needle in needles:
            mark = f'FilePath="{needle}"'
            idx = raw.find(mark)
            if idx >= 0:
                break
        if idx < 0:
            continue
        end = raw.find("<Song ", idx + 1)
        if end < 0:
            end = len(raw)
        block = raw[idx:end]
        if 'User1="' in block:
            block2 = re.sub(r'User1="[^"]*"', f'User1="{value}"', block, count=1)
        elif "<Tags " in block:
            block2 = block.replace("<Tags ", f'<Tags User1="{value}" ', 1)
        elif "</Song>" in block:
            block2 = block.replace("</Song>", f'<Tags User1="{value}"/>\n</Song>', 1)
        else:
            continue
        try:
            db.write_text(raw[:idx] + block2 + raw[end:], encoding="utf-8")
            wrote += 1
        except PermissionError:
            locked = True
    if wrote:
        return True, None
    if locked:
        return False, "VirtualDJ hat die Datenbank offen. VDJ schließen und nochmal schreiben."
    return False, "Track steht noch nicht in der VirtualDJ-Datenbank. Einmal in VDJ laden, VDJ schließen, dann erneut schreiben."


def write_albumartist_tag(filepath: str, text: str) -> tuple[bool, Optional[str]]:
    """Legacy alias — instruments are written to the configured instrument tag (see configured_tag)."""
    return write_configured_tag(filepath, text, "instrument")


def write_composer_tag(filepath: str, text: str) -> tuple[bool, Optional[str]]:
    return write_subgenre_tag(filepath, text)


# ── Analysis worker (runs in background thread) ────────────────────────

_analysis_lock = threading.Lock()
_is_analyzing = False
_job_mode = None
_job_model = None
_analysis_error: Optional[str] = None


def set_analyzing(flag: bool):
    global _is_analyzing, _analysis_error
    with _analysis_lock:
        _is_analyzing = flag
        if flag:
            _analysis_error = None


def active_mode() -> str:
    return _job_mode or load_config().get("analyze_mode") or "web"


def is_analyzing() -> bool:
    with _analysis_lock:
        return _is_analyzing


def get_analysis_error() -> Optional[str]:
    with _analysis_lock:
        return _analysis_error


def active_audio_model() -> str:
    return _job_model or load_config().get("audio_model") or "effnet"


AUDIO_PY_OK = {(3, 11), (3, 12), (3, 13), (3, 14)}
_py_install_lock = threading.Lock()


def run_text(cmd, timeout=30, env=None):
    """Capture child text. German Windows writes cp1252 (ü = 0xfc); do not let that kill the reader thread."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )


def python_version(exe: str) -> tuple[int, int]:
    try:
        proc = run_text([exe, "-c", "import sys; print(sys.version_info[0], sys.version_info[1])"], timeout=20)
        parts = (proc.stdout or "").split()
        if proc.returncode == 0 and len(parts) >= 2:
            return int(parts[0]), int(parts[1])
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return 0, 0


def find_pythons() -> List[Dict[str, Any]]:
    seen = set()
    paths: List[str] = []

    def add(raw: str) -> None:
        text = str(raw or "").strip().strip('"')
        if not text.lower().endswith("python.exe"):
            return
        path = Path(text)
        if not path.is_file():
            return
        key = str(path.resolve()).lower()
        if key in seen:
            return
        seen.add(key)
        paths.append(str(path.resolve()))

    add(sys.executable)
    try:
        listed = run_text(["py", "-0p"], timeout=15)
        for line in (listed.stdout or "").splitlines():
            parts = line.strip().split()
            if parts:
                add(parts[-1])
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        where = run_text(["where.exe", "python"], timeout=10)
        for line in (where.stdout or "").splitlines():
            add(line.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    local = os.environ.get("LOCALAPPDATA", "")
    program = os.environ.get("ProgramFiles", "")
    for root in (Path(local) / "Programs" / "Python", Path(program), Path("C:/")):
        if not root.is_dir():
            continue
        for exe in root.glob("Python*/python.exe"):
            add(str(exe))
    found = []
    for exe in paths[:12]:
        major, minor = python_version(exe)
        usable = (major, minor) in AUDIO_PY_OK
        onnx = False
        detail = ""
        if not usable:
            detail = f"Python {major}.{minor}: kein onnxruntime"
        else:
            try:
                probe = run_text([exe, "-c", "import onnxruntime; print(onnxruntime.__version__)"], timeout=20)
                onnx = probe.returncode == 0
                detail = ((probe.stdout or probe.stderr) or "").strip()[:120]
            except (OSError, subprocess.TimeoutExpired) as exc:
                detail = str(exc)[:120]
        found.append({
            "path": exe,
            "onnx": onnx,
            "usable": usable,
            "version": [major, minor],
            "detail": detail,
        })
    return found


def remember_python(exe: str) -> None:
    cfg = load_config()
    if cfg.get("python_path") == exe:
        return
    cfg["python_path"] = exe
    save_config(cfg)


def install_python_312() -> str:
    with _py_install_lock:
        found = find_pythons()
        usable = [item for item in found if item.get("usable")]
        if usable:
            usable.sort(key=lambda item: item.get("version") or [0, 0], reverse=True)
            return usable[0]["path"]
        logger.info("Installing Python 3.12 because 3.15 has no onnxruntime wheel")
        env = os.environ.copy()
        env["PYLAUNCHER_ALLOW_INSTALL"] = "1"
        try:
            run_text(["py", "install", "3.12"], timeout=300, env=env)
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            proc = run_text(["py", "-3.12", "-c", "import sys; print(sys.executable)"], timeout=40, env=env)
            exe = (proc.stdout or "").strip()
            if proc.returncode == 0 and Path(exe).is_file() and python_version(exe) in AUDIO_PY_OK:
                remember_python(exe)
                return exe
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            run_text(
                ["winget", "install", "-e", "--id", "Python.Python.3.12",
                 "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"],
                timeout=300,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        local = os.environ.get("LOCALAPPDATA", "")
        for root in (Path(local) / "Programs" / "Python", Path(local) / "Python"):
            for exe in root.glob("Python312*/python.exe"):
                if exe.is_file() and python_version(str(exe)) in AUDIO_PY_OK:
                    remember_python(str(exe.resolve()))
                    return str(exe.resolve())
        return ""


def audio_python() -> str:
    cfg_py = (load_config().get("python_path") or "").strip()
    if cfg_py and Path(cfg_py).is_file() and python_version(cfg_py) in AUDIO_PY_OK:
        return cfg_py
    found = find_pythons()
    usable = [item for item in found if item.get("usable")]
    usable.sort(key=lambda item: (bool(item.get("onnx")), item.get("version") or [0, 0]), reverse=True)
    if usable:
        remember_python(usable[0]["path"])
        return usable[0]["path"]
    return install_python_312()


def ensure_audio_deps(exe: str) -> tuple[bool, str]:
    if not exe or not Path(exe).is_file():
        return False, "Kein Python 3.11–3.14 für onnxruntime gefunden"
    if python_version(exe) not in AUDIO_PY_OK:
        return False, "Python 3.15 hat kein onnxruntime. Ein 3.12 wird gebraucht."
    check = "import av, numpy, onnxruntime"
    try:
        probe = run_text([exe, "-c", check], timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if probe.returncode == 0:
        return True, ""
    print(f"Installiere av numpy onnxruntime in {exe}")
    try:
        inst = subprocess.run([exe, "-m", "pip", "install", "av", "numpy", "onnxruntime"], timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if inst.returncode != 0:
        return False, "pip install fehlgeschlagen"
    probe = run_text([exe, "-c", check], timeout=30)
    if probe.returncode != 0:
        return False, ((probe.stderr or probe.stdout) or "Import nach der Installation fehlgeschlagen").strip()[-300:]
    return True, ""


def recognize_audio(filepath: str, model: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Run the selected local audio model. Python 3.15 has no onnxruntime wheel."""
    script = PLUGIN_DIR / "audio_style.py"
    model = model or active_audio_model()
    if model not in ("effnet", "maest", "both", "mtt"):
        model = "effnet"
    cfg_py = audio_python()
    if not cfg_py:
        return {"error": "Python 3.15 hat kein onnxruntime. Python 3.12 konnte nicht installiert werden."}
    ok, dep_err = ensure_audio_deps(cfg_py)
    if not ok:
        logger.error(f"AUDIO deps {cfg_py}: {dep_err}")
        return {"error": dep_err or "av numpy onnxruntime fehlen"}
    candidates = [[cfg_py, str(script), filepath, model]]
    last = "Audio-Python konnte das Skript nicht starten"
    for cmd in candidates:
        try:
            proc = run_text(cmd, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as exc:
            last = str(exc)
            continue
        raw = (proc.stdout or "").strip()
        if not raw:
            last = (proc.stderr or "audio worker leer").strip()[:300]
            continue
        try:
            data = json.loads(raw.splitlines()[-1])
        except json.JSONDecodeError:
            last = raw[:300]
            continue
        if data.get("error"):
            last = data["error"]
            continue
        logger.info(f"AUDIO {Path(filepath).name} | {data.get('subgenres')} | {data.get('scores')}")
        return data
    logger.error(f"AUDIO failed {filepath}: {last}")
    return {"error": last}


_api_lock = threading.Lock()
_api_running: Dict[str, str] = {}


def _track_label(tags: Dict[str, Any], filepath: str) -> str:
    artist = (tags.get("artist") or "").strip()
    title = (tags.get("title") or "").strip()
    if artist and title:
        return f"{artist} - {title}"
    return Path(filepath).name


def try_api_slot(filepath: str, label: str):
    workers = max(1, int(load_config().get("workers") or 1))
    with _api_lock:
        if filepath in _api_running or len(_api_running) >= workers:
            return False, list(_api_running.values())
        _api_running[filepath] = label
        return True, []


def release_api_slot(filepath: str) -> None:
    with _api_lock:
        _api_running.pop(filepath, None)


def ensure_local_llm() -> Optional[str]:
    if llm_local._listening(llm_local.ANALYZE_PORT):
        return None
    try:
        llm_local.start_servers(summarize=False)
    except (FileNotFoundError, OSError) as exc:
        return str(exc)
    for _ in range(90):
        if llm_local._listening(llm_local.ANALYZE_PORT):
            return None
        time.sleep(1)
    return "Lokale LLM startet nicht. Runtime und 3B-Modell in den Einstellungen laden."


def analyze_single_track(filepath: str, dry_run: bool, force: bool = False, mode: Optional[str] = None, audio_model: Optional[str] = None) -> Dict[str, Any]:
    """Process a single track: read tags → send to Hermes → write result."""
    display = Path(filepath).name

    support_error = tag_support(filepath)
    if support_error:
        logger.info(f"Unsupported, not sent to Hermes: {filepath} | {support_error}")
        set_status(filepath, 'unsupported', error=support_error)
        return {'status': 'unsupported', 'display': display, 'reason': support_error}

    # Keygen check
    if is_keygen(filepath):
        logger.info(f"Keygen skipped: {filepath}")
        return {'status': 'keygen', 'display': display}

    # Read tags
    tags = read_tags(filepath)
    genre = tags.get('genre', '') or ''
    # Ensure track exists in state (for /api/row calls)
    add_track(filepath)
    set_status(filepath, 'analyzing', genre=genre, artist=tags.get('artist', '') or '', title=tags.get('title', '') or '')
    composer_raw = tags.get('composer', '') or ''

    # Skip only when both composer and year are already written
    if not force and composer_raw.strip() and str(tags.get('date', '')).strip():
        logger.info(f"Skipped (composer and year set): {filepath}")
        set_status(filepath, 'skipped', genre=genre, subgenres=composer_raw.strip(), jahr=tags.get('date'))
        return {'status': 'skipped', 'display': display, 'reason': 'composer and year set'}

    artist = tags.get('artist', '') or '(no artist)'
    title = tags.get('title', '') or '(no title)'
    run_mode = mode or active_mode()
    logger.info(f"Analyzing: {filepath} | {run_mode}")
    held = False
    if run_mode == "audio":
        result = recognize_audio(filepath, audio_model)
    elif run_mode == "local":
        start_err = ensure_local_llm()
        if start_err:
            set_status(filepath, 'error', error=start_err, genre=genre)
            return {'status': 'error', 'display': display, 'reason': start_err}
        result = send_to_hermes(tags, mode="direct", backend="local")
    else:
        label = _track_label(tags, filepath)
        ok, running = try_api_slot(filepath, label)
        if not ok:
            return {'status': 'busy', 'display': display, 'running': running}
        held = True
        try:
            result = send_to_hermes(tags, mode="web" if run_mode in ("api", "web") else run_mode, backend="hermes")
        finally:
            release_api_slot(filepath)
            held = False

    if not result or 'subgenres' not in result:
        err_msg = (result or {}).get("error") or "Keine Subgenres erkannt"
        set_status(filepath, 'error', error=err_msg)
        logger.error(f"Error for {filepath}: {err_msg}")
        return {'status': 'error', 'display': display, 'reason': err_msg}

    subgenres = join_tags(result.get('subgenres', ''), result.get('einordnung') or '')
    if load_config().get("summarize") and active_mode() != "audio":
        subgenres = llm_local.shorten(subgenres)
    jahr = result.get('jahr')

    # Empty subgenres means Hermes could not verify anything — not an error.
    if not subgenres:
        set_status(filepath, 'unverified', genre=genre, jahr=jahr or 0)
        logger.info(f"No verified subgenres: {filepath}")
        return {'status': 'unverified', 'display': display, 'reason': 'no verified subgenres'}

    # Write to file
    if not dry_run:
        success, write_err = write_subgenre_tag(filepath, subgenres)
        year_note = ""
        if success and jahr and not str(tags.get('date', '')).strip():
            year_ok, year_err = write_year_tag(filepath, jahr)
            year_note = f" | Jahr {jahr}" if year_ok else f" | Jahr nicht geschrieben: {year_err}"
        extra_note = ""
        extra_value = ""
        dropped = []
        heard = recognize_audio(filepath, "mtt") or {}
        if heard.get("user1"):
            extra_value, dropped = filter_instrument_text(heard["user1"].strip())
            if dropped:
                logger.info(f"Instrumente ignoriert (Filter): {', '.join(dropped)} | {Path(filepath).name}")
        elif heard.get("error"):
            logger.warning(f"Instrumente {Path(filepath).name}: {heard['error']}")
        if success and extra_value:
            extra_ok, extra_err = write_configured_tag(filepath, extra_value, "instrument")
            tag_label = configured_tag_label("instrument")
            extra_note = f" | {tag_label} {extra_value}" if extra_ok else f" | {tag_label} nicht geschrieben: {extra_err}"
        elif success and dropped:
            extra_ok, extra_err = write_configured_tag(filepath, "", "instrument")
            tag_label = configured_tag_label("instrument")
            extra_note = f" | {tag_label} geleert" if extra_ok else f" | {tag_label} nicht geleert: {extra_err}"
        if success:
            set_status(filepath, 'success', subgenres=subgenres, jahr=jahr or 0, user1=extra_value, instrument_cleared=bool(dropped) and not extra_value)
            logger.info(f"Success: {filepath} → {subgenres}{year_note}{extra_note}")
            return {'status': 'success', 'display': display, 'subgenres': subgenres, 'jahr': jahr, 'extra': extra_value, 'extra_field': configured_tag("instrument")[0], 'instrument_cleared': bool(dropped) and not extra_value}
        else:
            set_status(filepath, 'error', error=write_err or "Write failed")
            logger.error(f"Write error for {filepath}: {write_err}")
            return {'status': 'write_error', 'display': display, 'reason': write_err}
    else:
        # Dry run — just record result without writing file
        set_status(filepath, 'success', subgenres=subgenres, jahr=jahr or 0)
        logger.info(f"Dry-run success: {filepath} → {subgenres}")
        return {'status': 'success', 'display': display, 'subgenres': subgenres, 'jahr': jahr}


def analyze_single_instruments(filepath: str) -> Dict[str, Any]:
    """Hear instruments of one track and write them to the configured instrument tag."""
    display = Path(filepath).name
    tags = read_tags(filepath)
    genre = tags.get('genre', '') or ''
    set_status(filepath, 'analyzing', genre=genre, artist=tags.get('artist', '') or '', title=tags.get('title', '') or '')
    heard = recognize_audio(filepath, "mtt") or {}
    text = (heard.get("user1") or "").strip()
    if not text:
        err = heard.get("error") or "Instrumente nicht unterscheidbar"
        set_status(filepath, 'error', error=err)
        logger.error(f"Instrumente: {filepath}: {err}")
        return {'status': 'error', 'display': display, 'reason': err}
    text, dropped = filter_instrument_text(text)
    if dropped:
        logger.info(f"Instrumente ignoriert (Filter): {', '.join(dropped)} | {display}")
    cleared = not text
    ok, err = write_configured_tag(filepath, text, "instrument")
    if ok:
        set_status(filepath, 'success', user1=text, instrument_cleared=cleared)
        logger.info(f"Instrumente: {filepath} → {text or '(gefiltert)'}")
        return {'status': 'success', 'display': display, 'extra': text, 'extra_field': configured_tag("instrument")[0], 'instrument_cleared': cleared}
    set_status(filepath, 'error', error=err or f"{configured_tag_label('instrument')} nicht geschrieben")
    logger.error(f"Instrumente: {filepath}: {err}")
    return {'status': 'error', 'display': display, 'reason': err or "Instrumente nicht geschrieben"}


def latest_release() -> Dict[str, Any]:
    repo = "kulimuh666/Kulimuh666s-Media-subgenre-analyzer"
    api = f"https://api.github.com/repos/{repo}/releases/latest"
    headers = {"User-Agent": "Kulimuh666-Media-Subgenre-Analyzer", "Accept": "application/vnd.github+json"}
    try:
        req = urllib.request.Request(api, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            release = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    tag = str(release.get("tag_name") or "")
    remote = int(re.sub(r"\D", "", tag) or "0")
    local_text = (PLUGIN_DIR / "VERSION").read_text(encoding="utf-8").strip() if (PLUGIN_DIR / "VERSION").is_file() else "0"
    local = int(re.sub(r"\D", "", local_text) or "0")
    return {"ok": True, "tag": tag, "remote": remote, "local": local, "current": remote <= local, "release": release}


def check_update_available() -> Dict[str, Any]:
    """Check for a newer GitHub release without applying it."""
    result = latest_release()
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error") or "Check failed"}
    if result["current"]:
        return {"ok": True, "current": True, "version": f"V.{result['local']:04d}", "remote": result["tag"], "message": f"Schon die neueste Version {result['tag']}."}
    return {"ok": True, "current": False, "version": f"V.{result['local']:04d}", "remote": result["tag"], "message": f"Neue Version verfügbar: {result['tag']}"}


def update_from_github() -> Dict[str, Any]:
    latest = latest_release()
    if not latest.get("ok"):
        return {"ok": False, "error": latest.get("error") or "Check failed"}
    release = latest.get("release") or {}
    tag = latest.get("tag") or ""
    remote = latest.get("remote") or 0
    local = latest.get("local") or 0
    if latest.get("current"):
        return {"ok": True, "current": True, "version": f"V.{local:04d}", "message": f"Schon die neueste Version V.{local:04d}."}
    repo = "kulimuh666/Kulimuh666s-Media-subgenre-analyzer"
    zip_url = ""
    prefix = f"https://github.com/{repo}/releases/download/"
    for asset in release.get("assets") or []:
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if name.lower().endswith(".zip") and url.startswith(prefix):
            zip_url = url
            break
    if not zip_url:
        return {"ok": False, "error": "Kein Zip in der neuesten Version."}
    try:
        req = urllib.request.Request(zip_url, headers={"User-Agent": "Kulimuh666-Media-Subgenre-Analyzer"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            blob = resp.read()
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    skip_names = {"config.json", "done.json", "state.json", "analyze.log"}
    skip_dirs = {"models", "runtime", "release", ".git", "__pycache__", "_GENRE fehlt"}
    written = []
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = Path(info.filename)
                if rel.is_absolute() or ".." in rel.parts or not rel.parts:
                    return {"ok": False, "error": "Zip enthält einen unsicheren Pfad."}
                if rel.parts[0] in skip_dirs or rel.name in skip_names:
                    continue
                if rel.suffix.lower() in {".mp3", ".flac", ".ogg", ".opus", ".m4a", ".zip"}:
                    continue
                target = PLUGIN_DIR.joinpath(*rel.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(info))
                written.append(rel.as_posix())
    except zipfile.BadZipFile:
        return {"ok": False, "error": "Zip ist beschädigt."}
    return {
        "ok": True,
        "current": False,
        "version": tag,
        "files": len(written),
        "message": f"Aktualisiert auf {tag}. Server-Fenster schließen und start_gui.bat neu starten. config.json und Modelle bleiben.",
    }


def probe_hermes(url: str, key: str) -> Dict[str, Any]:
    if not url or not key:
        return {"ok": False, "error": "Adresse oder Key fehlt"}
    payload = json.dumps({
        "model": "hermes-agent",
        "messages": [{"role": "user", "content": "Reply with the single word OK."}],
        "max_tokens": 16,
        "temperature": 0,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read(4000).decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        body = exc.read(400).decode("utf-8", "replace")
        return {"ok": False, "error": f"HTTP {exc.code}: {body[:300]}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    detail = ""
    try:
        parsed = json.loads(raw)
        detail = str(((parsed.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()[:200]
    except json.JSONDecodeError:
        detail = raw[:200]
    return {"ok": True, "status": status, "detail": detail or "Antwort ohne Text"}


def run_instruments(files: List[str]):
    """Hear instruments and write them to the configured instrument tag. Does not touch genre or composer."""
    set_analyzing(True)
    audio_files = [fp for fp in files if fp and Path(fp).is_file()]
    with _state_lock:
        _state_data["tracks"] = []
        _state_data["total_files"] = len(audio_files)
        _state_data["completed"] = 0
    if not audio_files:
        set_analyzing(False)
        return
    for fp in audio_files:
        add_track(fp)
        tags = read_tags(fp)
        update_track(fp, genre=tags.get("genre") or "", artist=tags.get("artist") or "", title=tags.get("title") or "", jahr=tags.get("date") or 0, user1=tags.get("albumartist") or "")
        if not is_analyzing():
            break
        set_status(fp, "analyzing")
        heard = recognize_audio(fp, "mtt") or {}
        text = (heard.get("user1") or "").strip()
        if text:
            text, dropped = filter_instrument_text(text)
            if dropped:
                logger.info(f"Instrumente ignoriert (Filter): {', '.join(dropped)} | {Path(fp).name}")
            cleared = not text
            ok, err = write_configured_tag(fp, text, "instrument")
            if ok:
                set_status(fp, "success", user1=text, instrument_cleared=cleared)
                logger.info(f"Instrumente: {fp} → {text or '(gefiltert)'}")
            else:
                set_status(fp, "error", error=err or f"{configured_tag_label('instrument')} nicht geschrieben")
        else:
            set_status(fp, "error", error=heard.get("error") or "Instrumente nicht unterscheidbar")
    set_analyzing(False)


def run_analysis(target_dir: str, dry_run: bool = False, limit: Optional[int] = None, files: Optional[List[str]] = None):
    """Run analysis on all tracks in target_dir (called from background thread)."""
    global _state_data

    set_analyzing(True)
    logger.info(f"Analysis started for {target_dir}")

    # Discover files
    if files:
        audio_files = [fp for fp in files if Path(fp).is_file()]
    else:
        audio_files = find_audio_files(target_dir)

    if not audio_files:
        set_status("dir", 'error', error=f"No audio files found in {target_dir}")
        save_state()
        set_analyzing(False)
        logger.info(f"No audio files found in {target_dir}")
        return

    if not files and limit and limit > 0:
        audio_files = audio_files[:limit]

    total = len(audio_files)
    logger.info(f"Found {total} audio files")

    # Register only this job. A leftover list from the last run must not come back in the status poll.
    with _state_lock:
        _state_data["tracks"] = []
        _state_data["total_files"] = len(audio_files)
        _state_data["completed"] = 0
    for fp in audio_files:
        add_track(fp)
        tags = read_tags(fp)
        update_track(
            fp,
            genre=tags.get('genre') or '',
            artist=tags.get('artist') or '',
            title=tags.get('title') or '',
            jahr=tags.get('date') or 0,
        )

    save_state()

    cfg = load_config()
    workers = max(1, int(cfg.get("workers", 1)))

    completed = 0
    analyzed = 0
    skipped = 0
    keygen_skipped = 0
    errors = 0

    # Process sequentially (API only handles 1 concurrent request)
    for i, filepath in enumerate(audio_files):
        if not is_analyzing():
            logger.info(f"Analysis cancelled at {i}/{total}")
            break

        result = analyze_single_track(filepath, dry_run)
        completed += 1

        status = result.get('status', 'unknown')
        if status == 'keygen':
            keygen_skipped += 1
        elif status in ('skipped',):
            skipped += 1
        elif status == 'success':
            analyzed += 1
        else:
            errors += 1

        # Progress update every track, save state
        if completed % max(1, workers) == 0 or completed >= total:
            _state_data["total_files"] = total
            _state_data["completed"] = analyzed
            save_state()

        logger.info(f"Progress: {completed}/{total} (+{analyzed}, -{skipped}, keygen:{keygen_skipped}, err:{errors})")

    # Final state save
    _state_data["total_files"] = total
    _state_data["completed"] = analyzed
    save_state()
    set_analyzing(False)
    global _job_mode, _job_model
    _job_mode = None
    _job_model = None

    logger.info(
        f"Analysis complete: {analyzed} success, {skipped} skipped, "
        f"{keygen_skipped} keygen, {errors} errors out of {total}"
    )


# ── HTTP Request Handler ────────────────────────────────────────────────

def reveal_in_explorer(filepath: str) -> None:
    """Select a file in Explorer. /select breaks on spaces and commas."""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
    shell32.ILCreateFromPathW.restype = ctypes.c_void_p
    shell32.ILFree.argtypes = [ctypes.c_void_p]
    shell32.ILFindLastID.argtypes = [ctypes.c_void_p]
    shell32.ILFindLastID.restype = ctypes.c_void_p
    shell32.SHOpenFolderAndSelectItems.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p), ctypes.c_ulong,
    ]
    shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long

    target = str(Path(filepath).resolve())
    folder = str(Path(target).parent)
    ole32.CoInitialize(None)
    pidl_folder = shell32.ILCreateFromPathW(folder)
    pidl_file = shell32.ILCreateFromPathW(target)
    if not pidl_folder or not pidl_file:
        raise OSError(f"shell could not parse {target}")
    try:
        relative = shell32.ILFindLastID(pidl_file)
        children = (ctypes.c_void_p * 1)(relative)
        hr = shell32.SHOpenFolderAndSelectItems(pidl_folder, 1, children, 0)
        if hr < 0:
            raise OSError(f"SHOpenFolderAndSelectItems failed: {hr}")
        _foreground_explorer(Path(target).parent.name)
    finally:
        shell32.ILFree(pidl_folder)
        shell32.ILFree(pidl_file)


def _foreground_explorer(folder_name: str) -> None:
    """Bring the Explorer window for this folder in front of the browser."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.BringWindowToTop.argtypes = [ctypes.c_void_p]
    user32.SetWindowPos.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_uint,
    ]

    time.sleep(0.3)
    found: List[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def visit(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        if cls.value != "CabinetWClass":
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        title = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title, length + 1)
        if folder_name.lower() in title.value.lower():
            found.append(hwnd)
        return True

    user32.EnumWindows(visit, 0)
    if not found:
        return
    hwnd = found[-1]
    HWND_TOPMOST = -1
    HWND_NOTOPMOST = -2
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_SHOWWINDOW = 0x0040
    user32.ShowWindow(hwnd, 9)
    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    kernel32.GetCurrentThreadId()


class VDJHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the VDJ Analyzer API."""

    def log_message(self, format, *args):
        """Override to suppress default stderr logging."""
        pass  # We log via our own logger instead

    def _send_json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, indent=2, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            return

    def _read_body(self) -> bytes:
        length = int(self.headers.get('Content-Length', 0))
        return self.rfile.read(length) if length > 0 else b''

    def _parse_json_body(self) -> Optional[Dict[str, Any]]:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode('utf-8'))
        except json.JSONDecodeError as e:
            logger.error(f"JSON parse error: {e}")
            self._send_json({"error": f"Invalid JSON: {e}"}, 400)
            return None

    # ── GET routes ────────────────────────────────────────────────────

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip('/')
        params = parse_qs(parsed.query)

        logger.info(f"GET {self.path}")

        # GUI-endpoints
        if path == '/health':
            self._handle_health()
        elif path == '/api/config':
            self._handle_get_config()
        elif path == '/api/files':
            self._handle_get_files(params)
        elif path == '/api/log':
            self._handle_get_log(params)
        elif path == '/api/python':
            current = (load_config().get("python_path") or "").strip()
            found = find_pythons()
            self._send_json({"current": current, "found": found})
        elif path == '/api/status':
            self._handle_get_status()
        elif path == '/api/llm':
            self._send_json(llm_local.status())
        elif path == '/api/tools':
            self._send_json(tools_status())
        elif path == '/api/audio':
            self._handle_get_audio(params)
        elif path == '/api/check-update':
            result = check_update_available()
            logger.info(f"Check update: {result.get('message') or result.get('error') or ''}")
            self._send_json(result, 200 if result.get("ok") else 400)
        else:
            self._send_json({"error": "Not found", "endpoints": [
                "GET /health",
                "POST /scan", "POST /analyze",
                "GET /api/config", "POST /api/config",
                "GET /api/files?dir=X",
                "GET /api/log", "GET /api/status"
            ]}, 404)

    def _handle_get_config(self):
        cfg = load_config()
        self._send_json(cfg)

    def _handle_health(self):
        raw = (PLUGIN_DIR / "VERSION").read_text(encoding="utf-8").strip()
        self._send_json({"status": "ok", "version": f"V.{raw}" if raw.isdigit() else raw})

    def _handle_get_files(self, params: Dict[str, List[str]]):
        target_dir = params.get('dir', [None])[0]
        if not target_dir:
            # Use config's target_dir as default
            cfg = load_config()
            target_dir = cfg.get("target_dir") or ""

        root = Path(target_dir)
        if not root.exists():
            self._send_json({
                "error": f"Ordner nicht gefunden: {target_dir}",
                "dir": target_dir,
                "count": 0,
                "shown": 0,
                "files": [],
            }, 404)
            return

        try:
            cap = int(params.get('limit', ['0'])[0] or 0)
        except ValueError:
            cap = 0
        after = params.get('after', [''])[0] or ''
        empty_only = params.get('empty_only', ['0'])[0] in ('1', 'true')
        passed_after = not after
        # One request must answer. A full-library tag walk never returns and the
        # table stays on the empty placeholder.
        deadline = time.monotonic() + 6.0
        shown = []
        complete = 0
        scanned = 0
        last = ""
        more = False
        logger.info(f"files start {target_dir} limit={cap} empty_only={empty_only}")
        for fp in iter_audio_paths(target_dir):
            if not passed_after:
                if fp == after:
                    passed_after = True
                continue
            if cap and len(shown) >= cap:
                more = True
                break
            if scanned and time.monotonic() > deadline:
                more = True
                break
            last = fp
            scanned += 1
            tags = read_tags(fp, probe_timeout=3)
            composer = (tags.get('composer') or '').strip()
            year = (tags.get('date') or '').strip()
            genre = (tags.get('genre') or '').strip()
            if genre:
                complete += 1
            if empty_only and (genre or composer):
                continue
            support_error = tag_support(fp)
            row = {
                "filepath": fp,
                "filename": Path(fp).name,
                "genre": tags.get('genre', ''),
                "artist": tags.get('artist', '') or '',
                "title": tags.get('title', '') or '',
                "composer": composer,
                "user1": tags.get("user1") or "",
                "albumartist": tags.get("albumartist") or "",
                "jahr": year,
            }
            if support_error:
                row["status"] = "unsupported"
                row["error"] = support_error
            else:
                row["status"] = "skipped" if (composer and year) else "pending"
            shown.append(row)
        logger.info(f"files done scanned={scanned} shown={len(shown)} more={more}")
        self._send_json({
            "dir": target_dir,
            "count": scanned,
            "shown": len(shown),
            "complete": complete,
            "files": shown,
            "more": more,
            "next_after": last,
            "scanned": scanned,
        })

    def _handle_get_log(self, params: Dict[str, List[str]]):
        lines = int(params.get('lines', ['100'])[0])
        try:
            with open(LOG_PATH, "r", encoding="utf-8") as f:
                all_lines = f.readlines()
            tail = all_lines[-lines:] if len(all_lines) > lines else all_lines
            self._send_json({"log": ''.join(tail), "total_lines": len(all_lines)})
        except FileNotFoundError:
            self._send_json({"log": "", "total_lines": 0})

    def _handle_get_status(self):
        state = get_state_copy()
        tracks = state.get("tracks", [])

        success_count = sum(1 for t in tracks if t.get("status") == "success")
        error_count = sum(1 for t in tracks if t.get("status") == "error")
        skipped_count = sum(1 for t in tracks if t.get("status") == "skipped")
        keygen_count = sum(1 for t in tracks if t.get("status") == "keygen")
        pending_count = sum(1 for t in tracks if t.get("status") == "pending")
        analyzing_count = sum(1 for t in tracks if t.get("status") == "analyzing")

        # Resume info from previous state
        resume_info = None
        if STATE_PATH.exists() and STATE_PATH.stat().st_size > 0:
            try:
                with open(STATE_PATH, "r", encoding="utf-8") as f:
                    prev_state = json.load(f)
                prev_tracks = prev_state.get("tracks", [])
                prev_success = sum(1 for t in prev_tracks if t.get("status") == "success")
                prev_pending = sum(1 for t in prev_tracks if t.get("status") == "pending")
                if prev_success > 0 or prev_pending > 0:
                    resume_info = {
                        "has_previous": True,
                        "previous_completed": prev_success,
                        "previous_pending": prev_pending,
                        "last_update": prev_state.get("last_update", ""),
                    }
            except Exception:
                pass

        self._send_json({
            "is_analyzing": is_analyzing(),
            "mutagen": EasyID3 is not None,
            "python": sys.executable,
            "analysis_error": get_analysis_error(),
            "state": {
                "total_files": state.get("total_files", 0),
                "completed": success_count,
                "success": success_count,
                "error": error_count,
                "skipped": skipped_count,
                "keygen_skipped": keygen_count,
                "pending": pending_count,
                "analyzing": analyzing_count,
            },
            "resume_info": resume_info,
            "tracks": [
                {
                    "filepath": t.get("filepath", ""),
                    "filename": Path(t.get("filepath", "")).name,
                    "status": t.get("status", ""),
                    "subgenres": t.get("subgenres", ""),
                    "genre": t.get("genre", ""),
                    "artist": t.get("artist", ""),
                    "title": t.get("title", ""),
                    "jahr": t.get("jahr", 0),
                    "user1": t.get("user1", ""),
                    "error": t.get("error", ""),
                }
                for t in tracks
            ],
        })

    # ── POST routes ───────────────────────────────────────────────────

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip('/')

        logger.info(f"POST {self.path}")

        if path == '/api/config':
            self._handle_post_config()
        elif path == '/api/analyze':
            self._handle_post_analyze()
        elif path == '/api/stop':
            set_analyzing(False)
            global _job_mode, _job_model
            _job_mode = None
            _job_model = None
            logger.info("Analysis stop requested")
            self._send_json({"message": "stop requested"})
        elif path == '/api/apply-genre':
            self._handle_apply_genre()
        elif path == '/api/apply-field':
            self._handle_apply_field()
        elif path == '/api/update':
            self._handle_update()
        elif path == '/api/test-api':
            self._handle_test_api()
        elif path == '/api/reveal':
            self._handle_reveal()
        elif path == '/api/row':
            self._handle_row()
        elif path == '/api/llm/download':
            self._handle_llm_download()
        elif path == '/api/tools/download':
            self._handle_tools_download()
        elif path == '/api/llm/start':
            self._handle_llm_start()
        elif path == '/api/instruments':
            self._handle_instruments()
        elif path == '/api/pick-folder':
            self._handle_pick_folder()
        elif path == '/api/reread':
            self._handle_reread()
        else:
            self._send_json({"error": "Not found"}, 404)

    def _handle_instruments(self):
        if is_analyzing():
            self._send_json({"error": "Analysis already running"}, 409)
            return
        body = self._parse_json_body() or {}
        files = [fp for fp in (body.get("files") or []) if isinstance(fp, str)]
        if not files:
            self._send_json({"error": "Keine Dateien in der Liste."}, 400)
            return
        threading.Thread(target=run_instruments, args=(files,), daemon=True).start()
        self._send_json({"message": f"Instrumentanalyse für {len(files)} Dateien", "count": len(files)})

    def _handle_pick_folder(self):
        script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$d.Description = 'Ziel-Ordner'; "
            "if ($d.ShowDialog() -eq 'OK') { $d.SelectedPath }"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-STA", "-NoProfile", "-Command", script],
                capture_output=True, text=True, timeout=120,
                encoding="utf-8", errors="replace",
            )
        except Exception as exc:
            self._send_json({"error": str(exc)}, 500)
            return
        path = (proc.stdout or "").strip()
        self._send_json({"path": path})

    def _handle_reread(self):
        body = self._parse_json_body() or {}
        files = body.get("files") or []
        out = []
        for fp in files[:200]:
            if not fp or not Path(fp).is_file():
                continue
            tags = read_tags(fp)
            out.append({
                "filepath": fp,
                "genre": tags.get("genre") or "",
                "composer": tags.get("composer") or "",
                "jahr": tags.get("date") or "",
                "user1": tags.get("user1") or "",
                "albumartist": tags.get("albumartist") or "",
                "artist": tags.get("artist") or "",
                "title": tags.get("title") or "",
            })
        self._send_json({"files": out})

    def _handle_get_audio(self, params: Dict[str, List[str]]):
        """Stream an audio file so the GUI can preview it."""
        fp = params.get('path', [None])[0]
        if not fp or not Path(fp).is_file():
            self._send_json({"error": "file not found"}, 404)
            return
        if Path(fp).suffix.lower() not in SUPPORTED_EXTENSIONS:
            self._send_json({"error": "unsupported format"}, 415)
            return

        mime = {
            '.mp3': 'audio/mpeg', '.flac': 'audio/flac',
            '.m4a': 'audio/mp4', '.mp4': 'audio/mp4', '.aac': 'audio/aac',
            '.ogg': 'audio/ogg', '.opus': 'audio/ogg',
            '.mkv': 'video/x-matroska', '.webm': 'video/webm',
        }[Path(fp).suffix.lower()]
        size = Path(fp).stat().st_size
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get('Range')
        if range_header and range_header.startswith('bytes='):
            spec = range_header.split('=', 1)[1].split('-')
            start = int(spec[0]) if spec[0] else 0
            end = int(spec[1]) if len(spec) > 1 and spec[1] else size - 1
            status = 206

        length = end - start + 1
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(length))
        self.send_header('Accept-Ranges', 'bytes')
        if status == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        try:
            with open(fp, 'rb') as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            return

    def _handle_tools_download(self):
        body = self._parse_json_body()
        if body is None:
            return
        which = body.get("which")
        try:
            started = start_tool_download(which)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        self._send_json({"which": which, "started": started})

    def _handle_llm_download(self):
        body = self._parse_json_body()
        if body is None:
            return
        which = body.get("which")
        try:
            started = llm_local.start_download(which)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, 400)
            return
        self._send_json({"which": which, "started": started})

    def _handle_llm_start(self):
        cfg = load_config()
        try:
            started = llm_local.start_servers(bool(cfg.get("summarize")))
        except (FileNotFoundError, OSError) as exc:
            logger.error(f"LLM start failed: {exc}")
            self._send_json({"error": str(exc)}, 400)
            return
        self._send_json({"started": started})

    def _handle_apply_genre(self):
        """Copy the given subgenre string into the file's genre tag."""
        body = self._parse_json_body()
        if body is None:
            return
        fp = body.get('filepath', '')
        genre = (body.get('genre') or '').strip()
        if not fp or not Path(fp).is_file():
            self._send_json({"error": "file not found"}, 404)
            return
        if not genre and not body.get('keep_status'):
            self._send_json({"error": "no genre given"}, 400)
            return
        ok, err = write_genre_tag(fp, genre)
        if not ok:
            self._send_json({"error": err or "write failed"}, 500)
            return
        if body.get('keep_status'):
            update_track(fp, genre=genre)
        else:
            set_status(fp, 'success', genre=genre)
        logger.info(f"Genre applied: {fp} → {genre}")
        self._send_json({"filepath": fp, "genre": genre})

    def _handle_apply_field(self):
        body = self._parse_json_body()
        if body is None:
            return
        fp = body.get("filepath") or ""
        field = body.get("field") or ""
        if field == "user1":
            field = "albumartist"
        value = (body.get("value") if body.get("value") is not None else "").strip()
        writers = {
            "genre": write_genre_tag,
            "composer": write_composer_tag,
            "user1": write_user1_tag,
            "albumartist": write_albumartist_tag,
        }
        if field not in writers:
            self._send_json({"error": "unknown field"}, 400)
            return
        if not fp or not Path(fp).is_file():
            self._send_json({"error": "file not found"}, 404)
            return
        ok, err = writers[field](fp, value)
        if not ok:
            self._send_json({"error": err or "write failed"}, 500)
            return
        logger.info(f"Field {field}: {fp} → {value}")
        self._send_json({"filepath": fp, "field": field, "value": value})

    def _handle_row(self):
        body = self._parse_json_body()
        if body is None:
            return
        fp = body.get("filepath") or ""
        mode = body.get("mode") or "api"
        model = body.get("model") if body.get("model") in ("effnet", "maest", "both") else None
        if mode in ("effnet", "maest", "both"):
            model = mode
            mode = "audio"
        elif mode != "instruments" and mode not in ("api", "local", "audio"):
            mode = "api"
        if not fp or not Path(fp).is_file():
            self._send_json({"error": "file not found"}, 404)
            return
        if mode == "instruments":
            result = analyze_single_instruments(fp)
            code = 200 if result.get("status") == "success" else 500
            self._send_json(result, code)
            return
        result = analyze_single_track(fp, False, force=True, mode=mode, audio_model=model)
        if result.get("status") == "busy":
            self._send_json({"busy": True, "running": result.get("running") or []}, 409)
            return
        code = 200 if result.get("status") == "success" else 500
        self._send_json(result, code)

    def _handle_update(self):
        result = update_from_github()
        logger.info(f"Update {result.get('version') or ''} ok={result.get('ok')} {result.get('error') or result.get('message') or ''}")
        self._send_json(result, 200 if result.get("ok") else 400)

    def _handle_test_api(self):
        body = self._parse_json_body()
        if body is None:
            return
        cfg = load_config()
        url = (body.get("hermes_url") or cfg.get("hermes_url") or "").strip()
        key = (body.get("api_key") or cfg.get("api_key") or "").strip()
        result = probe_hermes(url, key)
        logger.info(f"API test {url} ok={result.get('ok')} {result.get('error') or result.get('detail') or ''}")
        self._send_json(result, 200 if result.get("ok") else 400)

    def _handle_reveal(self):
        """Open Explorer with this file selected."""
        body = self._parse_json_body()
        if body is None:
            return
        fp = body.get("filepath", "")
        path = Path(fp)
        if not fp or not path.exists():
            self._send_json({"error": "file not found"}, 404)
            return
        target = str(path.resolve())
        try:
            reveal_in_explorer(target)
        except OSError as exc:
            logger.error(f"Reveal failed for {target}: {exc}")
            self._send_json({"error": str(exc)}, 500)
            return
        logger.info(f"Reveal: {target}")
        self._send_json({"filepath": target})

    def do_OPTIONS(self):
        """Handle CORS preflight requests."""
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        self.end_headers()

    def _handle_post_config(self):
        body = self._parse_json_body()
        if body is None:
            return

        cfg = load_config()

        # Validate and update fields
        valid_keys = set(DEFAULT_CONFIG.keys())
        for key in body:
            if key not in valid_keys:
                logger.warning(f"Unknown config key: {key}")

        for key, value in body.items():
            if key == "workers":
                cfg["workers"] = max(1, int(value))
            elif key == "dry_run":
                cfg["dry_run"] = bool(value)
            elif key == "limit":
                cfg["limit"] = int(value) if value is not None else None
            elif key == "timeout":
                cfg["timeout"] = int(value)
            elif key == "analyze_mode":
                cfg["analyze_mode"] = value if value in ("web", "direct", "audio") else "web"
            elif key == "audio_model":
                cfg["audio_model"] = value if value in ("effnet", "maest", "both") else "effnet"
            elif key == "extra_tag":
                cfg["extra_tag"] = "albumartist"
            elif key == "llm_backend":
                cfg["llm_backend"] = value if value in ("hermes", "local") else "hermes"
            elif key == "summarize":
                cfg["summarize"] = bool(value)
            elif key == "subgenre_tag":
                cfg["subgenre_tag"] = value if value in TAG_KEYS else "composer"
            elif key == "instrument_tag":
                cfg["instrument_tag"] = value if value in TAG_KEYS else "albumartist"
            elif key == "subgenre_tag_custom":
                cfg["subgenre_tag_custom"] = str(value or "").strip()[:64]
            elif key == "instrument_tag_custom":
                cfg["instrument_tag_custom"] = str(value or "").strip()[:64]
            elif key == "instrument_ignore":
                cfg["instrument_ignore"] = str(value or "").strip()[:400]
            else:
                cfg[key] = value

        save_config(cfg)
        logger.info(f"Config updated: {json.dumps(body, ensure_ascii=False)}")
        self._send_json({"config": cfg, "message": "Config saved"})

    def _handle_post_analyze(self):
        global _state_data

        body = self._parse_json_body()
        if body is None:
            return

        # Check if already analyzing
        if is_analyzing():
            self._send_json({"error": "Analysis already running"}, 409)
            return

        target_dir = body.get("dir", "")
        dry_run = bool(body.get("dry_run", False))
        limit = body.get("limit")
        resume = bool(body.get("resume", True))

        if not target_dir:
            cfg = load_config()
            target_dir = cfg.get("target_dir") or ""

        target_dir = str(Path(target_dir))

        # Validate directory exists on THIS machine
        if not Path(target_dir).exists():
            self._send_json({
                "error": f"Directory does not exist on the server PC: {target_dir}. The server only sees drives on the PC it runs on."
            }, 400)
            return

        # Start analysis in background thread
        picked = body.get("files") if isinstance(body.get("files"), list) else None
        forced = body.get("mode")
        forced_model = body.get("audio_model")
        global _job_mode, _job_model
        _job_mode = forced if forced in ("web", "direct", "audio") else None
        _job_model = forced_model if forced_model in ("effnet", "maest", "both") else None
        t = threading.Thread(
            target=run_analysis,
            args=(target_dir, dry_run, limit, picked),
            daemon=True,
        )
        t.start()

        self._send_json({
            "message": f"Analysis started for {target_dir}",
            "dir": target_dir,
            "dry_run": dry_run,
            "limit": limit,
        })


# ── Main / Entry Point ────────────────────────────────────────────────

def _kill_stale_servers() -> None:
    """Close already-running servers on this port before binding.

    Start jobs and stale instances from earlier sessions can hold the port and
    win the bind. The newest launch must win, so old PIDs are stopped first.
    """
    if os.name != "nt":
        return
    try:
        out = subprocess.run(
            ["netstat", "-ano"], capture_output=True, text=True, errors="replace", timeout=10
        ).stdout or ""
    except Exception:
        return
    pids = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and f":{SERVER_PORT}" in parts[1] and (parts[3].upper().startswith("ABH") or parts[3].upper() == "LISTENING"):
            try:
                pids.add(int(parts[4]))
            except ValueError:
                pass
    me = os.getpid()
    for pid in sorted(pids):
        if pid == me:
            continue
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=10
            )
            print(f"Gestoppte alte Server-Instance (PID {pid})")
        except Exception:
            continue


# ── Media-Tools (ffmpeg + MKVToolNix, Ordner tools/) ─────────────────────

TOOLS_DIR = PLUGIN_DIR / "tools"
FFMPEG_URL = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
MKVTOOLNIX_URL = "https://mkvtoolnix.download/windows/releases/104.0/mkvtoolnix-64-bit-104.0.7z"
_tool_jobs: Dict[str, Dict[str, Any]] = {}
_tool_lock = threading.Lock()


def tools_status() -> Dict[str, Any]:
    """Presence of the bundled media tools."""
    return {
        "ffmpeg": bool(_ff_bin("ffmpeg")),
        "ffprobe": bool(_ff_bin("ffprobe")),
        "mkvtoolnix": bool(_find_mkvtoolnix("mkvpropedit.exe")),
        "tools_dir": str(TOOLS_DIR),
        "jobs": {k: dict(v) for k, v in _tool_jobs.items()},
    }


def _tool_job(name: str, **fields) -> None:
    with _tool_lock:
        job = _tool_jobs.setdefault(name, {})
        job.update(fields)


def _download_file(url: str, dest: Path, name: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(part, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            _tool_job(name, bytes=done, total=total)
    part.replace(dest)


def _fetch_7za() -> Path:
    """Portable 7zr.exe, needed to unpack the MKVToolNix .7z archive."""
    exe = TOOLS_DIR / "7zr.exe"
    if exe.is_file():
        return exe
    _tool_job("mkvtoolnix", state="downloading", detail="7zip")
    _download_file("https://github.com/ip7z/7zip/releases/download/26.06/7zr.exe", exe, "mkvtoolnix")
    return exe


def _install_ffmpeg() -> None:
    _tool_job("ffmpeg", state="downloading", bytes=0, total=0, error="")
    z = TOOLS_DIR / "ffmpeg.zip"
    _download_file(FFMPEG_URL, z, "ffmpeg")
    _tool_job("ffmpeg", state="extracting")
    dest = TOOLS_DIR / "ffmpeg"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with zipfile.ZipFile(z) as zf:
        zf.extractall(dest)
    if not any(dest.rglob("ffmpeg.exe")):
        raise RuntimeError("ffmpeg.exe fehlt im Archiv")
    z.unlink(missing_ok=True)
    _tool_job("ffmpeg", state="done")
    logger.info(f"ffmpeg installiert: {dest}")


def _install_mkvtoolnix() -> None:
    _tool_job("mkvtoolnix", state="downloading", bytes=0, total=0, error="")
    arc = TOOLS_DIR / "mkvtoolnix.7z"
    _download_file(MKVTOOLNIX_URL, arc, "mkvtoolnix")
    _tool_job("mkvtoolnix", state="extracting")
    seven = _fetch_7za()  # 7zr.exe
    dest = TOOLS_DIR / "mkvtoolnix"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    proc = subprocess.run([str(seven), "x", f"-o{dest}", "-y", str(arc)],
                          capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(f"7za rc={proc.returncode}: {(proc.stderr or '')[:200]}")
    if not any(dest.rglob("mkvpropedit.exe")):
        raise RuntimeError("mkvpropedit.exe fehlt im Archiv")
    arc.unlink(missing_ok=True)
    _tool_job("mkvtoolnix", state="done")
    logger.info(f"MKVToolNix installiert: {dest}")


def _bundled_tool(kind: str, name: str) -> bool:
    """True only if the tool is present somewhere in the plugin's own tools/ folder."""
    base = TOOLS_DIR / ("ffmpeg" if kind == "ffmpeg" else "mkvtoolnix")
    return base.is_dir() and any(base.rglob(name))


def ensure_media_tools() -> None:
    """Download missing media tools into tools/. Safe to call at startup."""
    if not _bundled_tool("ffmpeg", "ffmpeg.exe") or not _bundled_tool("ffmpeg", "ffprobe.exe"):
        try:
            print("ffmpeg fehlt - wird geladen...")
            _install_ffmpeg()
            print("ffmpeg OK")
        except Exception as exc:
            _tool_job("ffmpeg", state="error", error=str(exc))
            logger.error(f"ffmpeg-Download fehlgeschlagen: {exc}")
            print(f"ffmpeg-Download fehlgeschlagen: {exc}")
    if not _bundled_tool("mkvtoolnix", "mkvpropedit.exe"):
        try:
            print("MKVToolNix fehlt - wird geladen...")
            _install_mkvtoolnix()
            print("MKVToolNix OK")
        except Exception as exc:
            _tool_job("mkvtoolnix", state="error", error=str(exc))
            logger.error(f"MKVToolNix-Download fehlgeschlagen: {exc}")
            print(f"MKVToolNix-Download fehlgeschlagen: {exc}")


def start_tool_download(which: str) -> bool:
    """Start a background (re)download of one media tool. Returns False if already running."""
    if which not in ("ffmpeg", "mkvtoolnix"):
        raise ValueError("unbekanntes Tool")
    with _tool_lock:
        if _tool_jobs.get(which, {}).get("state") in ("downloading", "extracting"):
            return False
        _tool_jobs[which] = {"state": "downloading", "error": ""}
    target = _install_ffmpeg if which == "ffmpeg" else _install_mkvtoolnix

    def run():
        try:
            target()
        except Exception as exc:
            _tool_job(which, state="error", error=str(exc))
            logger.error(f"Tool-Download {which} fehlgeschlagen: {exc}")

    threading.Thread(target=run, daemon=True).start()
    return True


def prepare_runtime() -> None:
    print("Pruefe Abhaengigkeiten...")
    ensure_media_tools()
    # GPU-Erkennung: wählt die richtige llama.cpp-Build (CUDA nur für NVIDIA,
    # Vulkan deckt AMD/Intel/sonstiges ab)
    gpu = llm_local.detect_gpu()
    needed = llm_local.runtime_catalog(gpu)
    installed = llm_local._installed_build()
    print(f"GPU erkannt: {gpu.upper()} -> Runtime: {needed['label']}")
    if installed and installed != llm_local._needed_build_token(gpu):
        print(f"Hinweis: installierte Runtime ist '{installed.upper()}' - fuer {gpu.upper()} ist {needed['label']} noetig. 'Runtime laden' (Einstellungen) laedt die richtige Build.")
    elif not llm_local._server_exe():
        print("Runtime fehlt - 'Runtime laden' (Einstellungen) laedt die richtige Build.")
    if mutagen_ready():
        print(f"mutagen OK")
    else:
        print("mutagen fehlt und konnte nicht installiert werden")
    exe = audio_python()
    if not exe:
        print("Kein Python 3.11-3.14. EffNet braucht 3.12, die Installation ist fehlgeschlagen.")
        return
    print(f"Audio-Python: {exe}")
    ok, err = ensure_audio_deps(exe)
    if ok:
        print("av, numpy, onnxruntime OK")
    else:
        print(f"Audio-Pakete fehlen: {err}")
    ok, model_err = llm_local.ensure_audio_models()
    if ok:
        print("Audio-Modelle OK")
    else:
        print(f"Audio-Modelle fehlen: {model_err}")


def main():
    """Start the VDJ Analyzer HTTP server."""
    print("=" * 60)
    ver = (PLUGIN_DIR / "VERSION").read_text(encoding="utf-8").strip() if (PLUGIN_DIR / "VERSION").is_file() else "?"
    print(f"Kulimuh666's Media Subgenre Analyzer Server V.{ver}")
    print("=" * 60)
    prepare_runtime()

    # Close stale instances on this port before binding
    _kill_stale_servers()

    # Start auto-save timer
    start_auto_save()
    logger.info("Auto-save started (every 30s)")

    server = ThreadingHTTPServer(('0.0.0.0', SERVER_PORT), VDJHandler)
    print(f"\n🚀 Server running on http://0.0.0.0:{SERVER_PORT}")
    print(f"   Endpoints:")
    print(f"     GET  /api/config          - Read configuration")
    print(f"     POST /api/config          - Update configuration")
    print(f"     GET  /api/files?dir=X     - List audio files")
    print(f"     POST /api/analyze         - Start analysis")
    print(f"     GET  /api/log             - Read log file")
    print(f"     GET  /api/status          - Status & progress")

    print("\nPress Ctrl+C to stop.\n")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n\nShutting down...")
        stop_auto_save()
        save_state()  # Final save
        logger.info("Server stopped by user")
        server.server_close()
        print("Goodbye.")


if __name__ == '__main__':
    main()
