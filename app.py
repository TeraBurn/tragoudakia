"""
Tragoudakia (Τραγουδάκια) - YouTube songs to MP3 for the car.

A small app (Windows and macOS) that runs only on this computer. Paste YouTube links
(videos or playlists), search for songs, and it saves MP3 files that car
radios can play, then copies them to a USB stick.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import plistlib
import queue
import re
import shutil
import socket
import string
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.request
import uuid
import webbrowser
from dataclasses import asdict, dataclass, field
from pathlib import Path

import selfupdate
import updater
from version import APP_VERSION

# The packaged app (Tragoudakia.exe / Tragoudakia.app, built with PyInstaller)
# keeps its data in %LOCALAPPDATA%\Tragoudakia (Windows) or
# ~/Library/Application Support/Tragoudakia (Mac) and saves songs to
# Music/Τραγουδάκια. Run from source, everything stays next to app.py.
FROZEN = getattr(sys, "frozen", False)
APP_DIR = Path(__file__).resolve().parent
if FROZEN:
    RES_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
    if sys.platform == "darwin":
        DATA_DIR = Path.home() / "Library" / "Application Support" / "Tragoudakia"
    else:
        DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Tragoudakia"
    DEFAULT_OUT = Path.home() / "Music" / "Τραγουδάκια"
    BIN_DIR = RES_DIR / "bin"
else:
    RES_DIR = DATA_DIR = APP_DIR
    DEFAULT_OUT = APP_DIR / "MP3s"
    BIN_DIR = Path(sys.executable).parent  # the venv's Scripts folder
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR = RES_DIR / "static"
SETTINGS_FILE = DATA_DIR / "settings.json"
HISTORY_FILE = DATA_DIR / "history.json"
PLAYLISTS_FILE = DATA_DIR / "playlists.json"
WORK_DIR = DATA_DIR / ".work"
UPDATES_DIR = DATA_DIR / "updates"
HOST = "127.0.0.1"
PORT = 8765
MAX_PARALLEL = 6
DEFAULT_PARALLEL = 3

# yt-dlp needs the "deno" JavaScript runtime to read YouTube pages.
os.environ["PATH"] = str(BIN_DIR) + os.pathsep + os.environ.get("PATH", "")
# Newer yt-dlp downloaded by the .exe (see updater.py) wins over the bundled one.
YTDLP_VERSIONS = updater.activate(UPDATES_DIR) if FROZEN else {}
UPDATE_STATUS: dict = {}

import imageio_ffmpeg  # noqa: E402
import yt_dlp  # noqa: E402
from flask import Flask, abort, jsonify, request, send_from_directory  # noqa: E402
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, TPE2, TRCK, ID3NoHeaderError  # noqa: E402

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


# --------------------------------------------------------------------------
# Settings and small JSON "databases"
# --------------------------------------------------------------------------
class JsonStore:
    def __init__(self, path: Path, defaults: dict | None = None):
        self.path = path
        self.lock = threading.RLock()
        self.data = dict(defaults or {})
        try:
            self.data.update(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)


SETTINGS = JsonStore(SETTINGS_FILE, {"output_dir": str(DEFAULT_OUT), "parallel": DEFAULT_PARALLEL})
# "<folder>|<video id>" -> {"title", "files", "no", "date"}: what was already downloaded where.
HISTORY = JsonStore(HISTORY_FILE)
# playlist id -> {"url", "title", "folder", "count", "updated", "new"}: playlists to keep up to date.
PLAYLISTS = JsonStore(PLAYLISTS_FILE)


def out_dir() -> Path:
    p = Path(SETTINGS.data["output_dir"])
    p.mkdir(parents=True, exist_ok=True)
    return p


def in_history(folder: str, video_id: str | None) -> bool:
    with HISTORY.lock:
        return bool(video_id) and f"{folder}|{video_id}" in HISTORY.data


def add_history(folder: str, video_id: str | None, title: str, files: list[str], no: int) -> None:
    if not video_id:
        return
    with HISTORY.lock:
        HISTORY.data[f"{folder}|{video_id}"] = {"title": title, "files": files, "no": no,
                                                 "date": time.strftime("%Y-%m-%d %H:%M")}
        HISTORY.save()


# --------------------------------------------------------------------------
# Text helpers (titles, file names, Greek)
# --------------------------------------------------------------------------
_JUNK_WORDS = (
    r"official|video|videoclip|lyrics?|audio|hd|hq|4k|1080p|720p|visuali[sz]er|mv|clip|"
    r"remaster(?:ed)?|full\s+song|animated|explicit|"
    r"επίσημο|επισημο|βίντεο|βιντεο|στίχοι|στιχοι|βιντεοκλίπ|βιντεοκλιπ"
)
_JUNK_BRACKETS = re.compile(r"\s*[(\[{【][^)\]}】]*\b(?:" + _JUNK_WORDS + r")\b[^)\]}】]*[)\]}】]", re.I)


def clean_title(title: str) -> str:
    """'Baby Shark | #babyshark | Kids Songs (Official Video)' -> 'Baby Shark'."""
    original = unicodedata.normalize("NFC", title or "").strip()
    t = _JUNK_BRACKETS.sub("", original)
    t = re.sub(r"#[^\s#]+", "", t)
    parts = [p.strip() for p in re.split(r"[|｜•]", t) if p.strip()]
    if parts:
        t = parts[0]
    # 'Song - Official Animation Video' -> 'Song'
    t = re.sub(r"\s+[-–—]\s+[^-–—]*\b(?:official|επίσημο|επισημο)\b[^-–—]*$", "", t, flags=re.I)
    t = re.sub(r"\.(?:flv|mp4|avi|wmv|mkv|mov|mp3|webm)\s*$", "", t, flags=re.I)  # 'Song.flv'
    t = re.sub(r"^@", "", t)
    t = re.sub(r"\s*\bM/V\s*$", "", t, flags=re.I)  # 'Song M/V'
    t = re.sub(r"\s{2,}", " ", t).strip(" -–—_.,:")
    return t or original or "track"


_GREEK = {
    "ΑΙ": "AI", "ΑΥ": "AV", "ΕΥ": "EV", "ΟΥ": "OU", "ΜΠ": "MP", "ΝΤ": "NT", "ΓΚ": "GK", "ΓΓ": "NG",
    "Α": "A", "Β": "V", "Γ": "G", "Δ": "D", "Ε": "E", "Ζ": "Z", "Η": "I", "Θ": "TH", "Ι": "I",
    "Κ": "K", "Λ": "L", "Μ": "M", "Ν": "N", "Ξ": "X", "Ο": "O", "Π": "P", "Ρ": "R", "Σ": "S",
    "Τ": "T", "Υ": "Y", "Φ": "F", "Χ": "CH", "Ψ": "PS", "Ω": "O",
}


def greeklish(text: str) -> str:
    """Greek -> Latin letters, for old radios that can't show Greek."""
    # Strip accents (ά -> α, ϊ -> ι) but keep the base letters.
    base = "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")
    base = base.replace("ς", "σ")
    out, i = [], 0
    while i < len(base):
        two, one = base[i:i + 2], base[i]
        if two.upper() in _GREEK and len(two) == 2:
            rep, step, src = _GREEK[two.upper()], 2, two
        elif one.upper() in _GREEK:
            rep, step, src = _GREEK[one.upper()], 1, one
        else:
            out.append(one)
            i += 1
            continue
        if src.islower():
            rep = rep.lower()
        elif len(rep) > 1 and not (len(src) > 1 and src.isupper()):
            # Capital followed by lowercase text: 'Θάλασσα' -> 'Thalassa'
            nxt = base[i + step:i + step + 1]
            if not nxt.isupper():
                rep = rep.capitalize()
        out.append(rep)
        i += step
    return "".join(out)


_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_name(text: str, maxlen: int = 80) -> str:
    """File/folder name that works on Windows and on FAT32 USB sticks.
    Keeps letters of every language (Greek included), drops emoji/symbols."""
    text = unicodedata.normalize("NFC", text)
    chars = []
    for ch in text:
        cat = unicodedata.category(ch)
        chars.append(ch if cat[0] in "LNM" or ch in " -_.,'()&!+" else " ")
    s = re.sub(r"\s+", " ", "".join(chars)).strip(" .")
    s = s[:maxlen].rstrip(" .")
    if s.upper() in _RESERVED:
        s = "_" + s
    return s or "track"


def strip_topic(name: str | None) -> str:
    name = re.sub(r"\s*-\s*Topic$", "", name or "")
    name = re.sub(r"\s*(?:VEVO|Official|Official Channel|Επίσημο Κανάλι)$", "", name, flags=re.I)
    return name.strip()


def display_title(raw: str, opts: dict) -> str:
    t = clean_title(raw) if opts.get("clean_titles", True) else unicodedata.normalize("NFC", raw or "track")
    # Emoji and symbols show up as boxes on car radios.
    t = "".join(c for c in t if unicodedata.category(c) not in ("So", "Sk", "Cs", "Co", "Cn", "Cf"))
    t = re.sub(r"\s{2,}", " ", t).strip() or "track"
    if opts.get("greeklish"):
        t = greeklish(t)
    return t


def maybe_greeklish(text: str, opts: dict) -> str:
    return greeklish(text) if opts.get("greeklish") else text


# --------------------------------------------------------------------------
# Audio processing (ffmpeg)
# --------------------------------------------------------------------------
# Anything quieter than this counts as silence. -50 dB is very quiet, so soft
# intros / fade-outs of the actual music are kept.
SILENCE_DB = "-50dB"
KEEP_START, KEEP_END = 0.2, 0.5   # seconds of silence kept so songs don't start/stop abruptly
# "Car mode": a gentle compressor that lifts quiet passages so they aren't
# lost under road noise (threshold ≈ -21 dB, ratio 3:1, +4 dB make-up).
CAR_FILTER = "acompressor=threshold=0.089:ratio=3:attack=15:release=250:knee=2.8:makeup=1.6"
# Volume levelling targets: (integrated loudness LUFS, true-peak dBTP)
# (loudness LUFS, peak ceiling dBTP). "even" is the default: loud and every song the same.
VOLUME_TARGETS = {"even": (-11.0, -1.0), "car": (-10.0, -1.0), "soft": (-17.0, -2.0)}
MAX_LIMIT_DB = 7.0            # at most this much peak limiting; beyond it we turn the song down instead
SPLIT_MIN_SECONDS = 10 * 60   # only split videos at least this long into songs
MIN_CHAPTER_SECONDS = 15


def run_ffmpeg(args: list[str]) -> str:
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    r = subprocess.run([FFMPEG, "-hide_banner", "-nostdin", "-y", *args], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", creationflags=flags)
    if r.returncode != 0:
        tail = " ".join(r.stderr.strip().splitlines()[-2:])
        raise UserError("err_convert", text=tail[:200])
    return r.stderr


def _seconds(hms: str) -> float:
    h, m, sec = hms.split(":")
    return int(h) * 3600 + int(m) * 60 + float(sec)


def analyse(inputs: list[str], pre: list[str], silence: bool, loudness: bool, duration: float) -> dict:
    """One quick read-through of the song that finds the silent start/end and
    measures its loudness (EBU R128) and true peak."""
    chain = list(pre)
    if silence:
        chain.append(f"silencedetect=n={SILENCE_DB}:d=0.3")
    if loudness:
        chain.append("ebur128=peak=true:framelog=quiet")
    err = run_ffmpeg([*inputs, "-map", "0:a:0", "-af", ",".join(chain), "-f", "null", "-"])
    result: dict = {}

    if silence:
        events = re.findall(r"silence_(start|end): (-?[\d.]+)", err)
        spans: list[list[float | None]] = []
        for kind, value in events:
            if kind == "start":
                spans.append([float(value), None])
            elif spans and spans[-1][1] is None:
                spans[-1][1] = float(value)
        times = [_seconds(t) for t in re.findall(r"time=(\d+:\d+:[\d.]+)", err)]
        total = max([duration, *times, *(e for _, e in spans if e)], default=0)
        lead, tail = 0.0, None
        if spans and spans[0][0] <= 0.05 and spans[0][1]:
            lead = max(0.0, spans[0][1] - KEEP_START)
        if spans:
            s0, e0 = spans[-1]
            if (e0 is None or e0 >= total - 0.5) and s0 > lead + 1:
                tail = s0 + KEEP_END
        result["lead"], result["tail"] = lead, tail

    if loudness:
        i = re.findall(r"I:\s+(-?[\d.]+|-inf) LUFS", err)
        pk = re.findall(r"Peak:\s+(-?[\d.]+|-inf) dBFS", err)
        if i and pk and i[-1] != "-inf" and pk[-1] != "-inf" and float(i[-1]) > -70:
            result["lufs"], result["peak"] = float(i[-1]), float(pk[-1])
    return result


def encode_mp3(src: Path, dst: Path, opts: dict, *, start: float = 0, length: float = 0,
               cut: list[tuple[float, float]] | None = None, duration: float = 0) -> None:
    """Turn downloaded audio into a car-friendly MP3, applying the chosen
    clean-ups. `cut` = parts to remove (seconds, relative to `start`).
    Two passes: a quick measuring pass, then a single encode."""
    inputs = (["-ss", f"{start:.3f}"] if start else []) + (["-t", f"{length:.3f}"] if length else []) + ["-i", str(src)]
    chain: list[str] = []
    if cut:
        cond = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in cut)
        chain += [f"aselect='not({cond})'", "asetpts=N/SR/TB"]
        duration = max(1.0, duration - sum(b - a for a, b in cut))
    car = [CAR_FILTER] if opts.get("car_mode") else []
    target = VOLUME_TARGETS.get(opts.get("volume", "off"))
    trim = opts.get("trim_silence", True)

    info = analyse(inputs, chain, trim, bool(target), duration) if (trim or target) else {}
    # Car mode changes loudness, so measure loudness after it.
    if target and car:
        info.update({k: v for k, v in analyse(inputs, chain + car, False, True, duration).items()})

    if info.get("lead") or info.get("tail"):
        trim_f = f"atrim=start={info['lead']:.3f}" + (f":end={info['tail']:.3f}" if info.get("tail") else "")
        chain += [trim_f, "asetpts=N/SR/TB"]
    chain += car
    if target and "lufs" in info:
        gain = target[0] - info["lufs"]
        over = info["peak"] + gain - target[1]
        if over > MAX_LIMIT_DB:          # very peaky song: don't squash it, just play it a bit quieter
            gain -= over - MAX_LIMIT_DB
        chain.append(f"volume={gain:.2f}dB")
        if info["peak"] + gain > target[1]:
            chain.append(f"alimiter=limit={10 ** (target[1] / 20):.4f}:attack=5:release=50:level=false")

    quality = str(opts.get("quality", "192"))
    if quality not in ("128", "192", "256", "320"):
        quality = "192"
    args = [*inputs, "-map", "0:a:0", "-map_metadata", "-1", "-map_chapters", "-1"]
    if chain:
        args += ["-af", ",".join(chain)]
    args += ["-ar", "44100", "-c:a", "libmp3lame", "-b:a", f"{quality}k", "-id3v2_version", "3", str(dst)]
    run_ffmpeg(args)


def make_cover(thumb: Path | None, tmp: Path) -> bytes | None:
    """Square 500x500 JPEG cover (YouTube pictures are wide with black bars)."""
    if not thumb:
        return None
    out = tmp / "cover.jpg"
    try:
        run_ffmpeg(["-i", str(thumb), "-vf", "crop='min(iw,ih)':'min(iw,ih)',scale=500:500:flags=lanczos",
                    "-frames:v", "1", "-q:v", "3", str(out)])
        return out.read_bytes()
    except (RuntimeError, OSError):
        return None


def tag_mp3(path: Path, title: str, artist: str, album: str, no: int, total: int, cover: bytes | None) -> None:
    """Write tags as ID3v2.3 + UTF-16: the combination car radios display best,
    including Greek and other non-English letters."""
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()
    tags.clear()
    tags.add(TIT2(encoding=1, text=title))
    if artist:
        tags.add(TPE1(encoding=1, text=artist))
        tags.add(TPE2(encoding=1, text=artist))
    if album:
        tags.add(TALB(encoding=1, text=album))
    if no:
        tags.add(TRCK(encoding=1, text=f"{no}/{total}" if total else str(no)))
    if cover:
        tags.add(APIC(encoding=0, mime="image/jpeg", type=3, desc="", data=cover))
    tags.update_to_v23()
    tags.save(path, v2_version=3, v1=0)  # v1=0: no old Latin-only ID3v1 tag (it can't hold Greek)


def sponsor_segments(video_id: str, duration: float) -> list[tuple[float, float]]:
    """Non-music parts (talking, skits, intros) of a music video, as marked by
    the SponsorBlock community. Only a 4-character hash prefix of the video id
    is sent, so the service doesn't learn which video this is."""
    if not re.fullmatch(r"[\w-]{11}", video_id or ""):
        return []
    prefix = hashlib.sha256(video_id.encode()).hexdigest()[:4]
    url = (f"https://sponsor.ajay.app/api/skipSegments/{prefix}"
           "?service=YouTube&categories=%5B%22music_offtopic%22%5D")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)
    except (urllib.error.URLError, OSError, ValueError):
        return []
    segs = []
    for v in data if isinstance(data, list) else []:
        if v.get("videoID") != video_id:
            continue
        for s in v.get("segments", []):
            if s.get("category") == "music_offtopic" and s.get("actionType", "skip") == "skip":
                a, b = (float(x) for x in s["segment"][:2])
                if duration:
                    a, b = max(0.0, a), min(duration, b)
                if b - a >= 0.5:
                    segs.append((a, b))
    segs.sort()
    merged: list[tuple[float, float]] = []
    for a, b in segs:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    # Safety: if "non-music" would remove most of the video, don't trust it.
    if duration and sum(b - a for a, b in merged) > duration * 0.6:
        return []
    return merged


# Words that show a long video is a collection of songs, or a cartoon/story
# (which should stay in one piece). Accents are ignored when matching.
SONG_WORDS = ("τραγουδ", "song", "rhyme", "lyric", "στιχο", "karaoke", "καραοκε", "music", "μουσικ",
              "album", "medley", "νανουρισμ", "lullab", "καλαντα", "χορωδ", "hits", "μελωδ")
STORY_WORDS = ("cartoon", "episode", "επεισοδ", "tv show", "κινουμενα σχεδια", "παραμυθ", "story", "stories",
               "ιστορι", "season", "adventure", "περιπετει", "movie", "ταινια", "film")


def _plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text or "") if unicodedata.category(c) != "Mn").lower()


def is_song_compilation(info: dict) -> bool:
    """True for '1 hour of kids songs'-type videos, False for cartoons/stories.
    Words in the title count most, then tags and the start of the description."""
    title = _plain(info.get("title"))
    tags = _plain(" ".join(info.get("tags") or []))
    desc = _plain((info.get("description") or "")[:600])

    def score(words: tuple[str, ...]) -> int:
        return sum(3 * (w in title) + (w in tags) + (w in desc) for w in words)

    songs = score(SONG_WORDS) + (3 if "Music" in (info.get("categories") or []) else 0)
    return songs > 0 and songs > score(STORY_WORDS)


def usable_chapters(info: dict) -> list[tuple[float, float, str]]:
    """Chapters of a long song compilation ('1 hour of kids songs')."""
    duration = float(info.get("duration") or 0)
    chapters = sorted(info.get("chapters") or [], key=lambda c: float(c.get("start_time") or 0))
    if duration < SPLIT_MIN_SECONDS or len(chapters) < 3 or not is_song_compilation(info):
        return []
    out = []
    for i, c in enumerate(chapters):
        start = float(c.get("start_time") or 0)
        # Before download, chapters only have start times: a song ends where the next one starts.
        end = float(c.get("end_time") or (chapters[i + 1].get("start_time") if i + 1 < len(chapters) else duration))
        if end - start >= MIN_CHAPTER_SECONDS:
            title = re.sub(r"^\s*\d{1,3}\s*[.)\-–:]\s*", "", c.get("title") or "") or f"{T('part')} {i + 1}"
            out.append((start, end, title))
    if len(out) < 2:
        return []
    # Only trust chapters that look like a list of songs: they start near the
    # beginning and none is far longer than the others (not 3 short bits + 50 min).
    lengths = sorted(b - a for a, b, _ in out)
    median = lengths[len(lengths) // 2]
    if out[0][0] > 60 or lengths[-1] > max(10 * 60, 4 * median):
        return []
    return out


# --------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------
@dataclass
class Job:
    id: str
    kind: str                 # "resolve" (look up link) | "track" (download one song) | "playlist" (header row)
    source: str               # what the user typed
    url: str
    opts: dict
    title: str = ""
    status: str = "queued"    # queued, looking, downloading, converting, done, skipped, error, cancelled, playlist
    progress: float = 0.0
    message: str | dict = ""   # text, or M(key, ...) shown in the chosen language
    folder: str = ""          # sub-folder inside the output folder
    file: str = ""            # final path relative to output folder
    album: str = ""
    track_no: int = 0
    track_total: int = 0
    duration: float = 0.0     # seconds, if known
    video_id: str = ""
    parent: str = ""
    created: float = field(default_factory=time.time)


JOBS: dict[str, Job] = {}
ORDER: list[str] = []
LOCK = threading.RLock()
QUEUE: "queue.Queue[str]" = queue.Queue()


class Gate:
    """Lets only N jobs work at the same time; N can change while running."""

    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.active = 0

    def limit(self) -> int:
        try:
            return max(1, min(MAX_PARALLEL, int(SETTINGS.data.get("parallel", DEFAULT_PARALLEL))))
        except (TypeError, ValueError):
            return DEFAULT_PARALLEL

    def __enter__(self):
        with self.cond:
            while self.active >= self.limit():
                self.cond.wait(timeout=1)
            self.active += 1

    def __exit__(self, *exc):
        with self.cond:
            self.active -= 1
            self.cond.notify_all()


GATE = Gate()


def new_job(**kw) -> Job:
    job = Job(id=uuid.uuid4().hex[:12], **kw)
    with LOCK:
        JOBS[job.id] = job
    return job


def enqueue(job: Job) -> None:
    with LOCK:
        if job.id not in ORDER:
            ORDER.append(job.id)
    QUEUE.put(job.id)


def M(key: str, **args) -> dict:
    """A message for the screen, by key. The page shows it in the chosen language."""
    return {"k": key, "a": args}


class UserError(RuntimeError):
    """A problem to show the user, by message key."""

    def __init__(self, key: str, **args):
        super().__init__(key)
        self.key, self.args_ = key, args


SERVER_TEXT = {
    "el": {"name": "Τραγουδάκια", "part": "Μέρος", "playlist": "Λίστα", "pick": "Πού να αποθηκεύονται τα MP3;",
           "close": "Φτιάχνονται ακόμα τραγούδια. Να κλείσει; Όσα δεν τελείωσαν θα χαθούν."},
    "en": {"name": "Tragoudakia", "part": "Part", "playlist": "Playlist", "pick": "Where should the MP3s be saved?",
           "close": "Songs are still being made. Close anyway? Unfinished songs will be lost."},
}


def T(key: str) -> str:
    """Text the app itself writes (dialogs, fallback names), in the chosen language."""
    return SERVER_TEXT.get(SETTINGS.data.get("lang"), SERVER_TEXT["el"])[key]


def update(job: Job, **kw) -> None:
    with LOCK:
        for k, v in kw.items():
            setattr(job, k, v)


def friendly_error(err: object) -> dict:
    if isinstance(err, UserError):
        return M(err.key, **err.args_)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(err)).replace("ERROR: ", "").strip()
    low = msg.lower()
    if "confirm your age" in low or "age-restricted" in low or "inappropriate for some users" in low:
        return M("err_age")
    if "private video" in low:
        return M("err_private")
    if "not a bot" in low:
        return M("err_bot")
    if "video unavailable" in low or "not available" in low:
        return M("err_unavailable")
    if "getaddrinfo" in low or "unable to download webpage" in low or "timed out" in low:
        return M("err_network")
    msg = re.sub(r"^\[[^\]]+\]\s*[\w-]+:\s*", "", msg)
    return M("err_other", text=msg[:300])


def base_opts() -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "ffmpeg_location": FFMPEG,
        "socket_timeout": 30,
        "retries": 5,
        "fragment_retries": 5,
    }


def make_track(job: Job, url: str, raw_title: str, folder: str, album: str, no: int = 0, total: int = 0,
               duration: float | None = 0, video_id: str | None = "") -> None:
    update(job, kind="track", url=url, title=display_title(raw_title, job.opts), folder=folder, album=album,
           track_no=no, track_total=total, status="queued", message="", duration=float(duration or 0),
           video_id=video_id or "")


def resolve(job: Job) -> None:
    """Look up what the user pasted: a playlist, a search, or another site's link."""
    update(job, status="looking", message=M("looking"))
    o = base_opts()
    o.update(extract_flat="in_playlist", noplaylist=not job.opts.get("whole_playlist"))
    with yt_dlp.YoutubeDL(o) as ydl:
        info = ydl.extract_info(job.url, download=False)

    user_folder = job.opts.get("folder", "")
    if info.get("_type") not in ("playlist", "multi_video"):
        # A single video (from a site other than YouTube, usually).
        make_track(job, info.get("webpage_url") or job.url, info.get("title") or info.get("id"),
                   user_folder, user_folder, duration=info.get("duration"), video_id=info.get("id"))
        download_track(job)
        return

    entries = [e for e in (info.get("entries") or []) if e]

    def unavailable(e: dict) -> bool:
        # Private/deleted videos appear with no title and no length (or a placeholder title).
        return (e.get("title") or "") in ("[Private video]", "[Deleted video]") or not (e.get("title") or e.get("duration"))

    videos = [e for e in entries if e.get("ie_key") not in ("YoutubeTab",)]
    hidden = sum(1 for e in videos if unavailable(e))
    if job.url.startswith("ytsearch"):
        if not videos:
            raise UserError("err_search_none")
        e = next((v for v in videos if not unavailable(v)), videos[0])
        make_track(job, e.get("url") or f"https://www.youtube.com/watch?v={e['id']}",
                   e.get("title") or e.get("id"), user_folder, user_folder,
                   duration=e.get("duration"), video_id=e.get("id"))
        download_track(job)
        return
    if not videos:
        if any(e.get("ie_key") == "YoutubeTab" for e in entries):
            raise UserError("err_channel")
        raise UserError("err_pl_empty")

    pl_title = maybe_greeklish(info.get("title") or T("playlist"), job.opts)
    folder = user_folder or safe_name(pl_title, 60)
    total = len(videos)
    skip = job.opts.get("skip_done", True)
    # Numbers follow the playlist positions (unavailable videos leave a gap), so the car plays them in order.
    new = [(n, e) for n, e in enumerate(videos, 1)
           if not unavailable(e) and not (skip and in_history(folder, e.get("id")))]
    already = total - hidden - len(new)

    msg = M("pl_summary", songs=total - hidden, new=len(new), already=already, hidden=hidden)
    update(job, kind="playlist", status="playlist", title=pl_title, folder=folder, message=msg, track_total=total)

    # Remember real playlists so they can be updated later (not YouTube "Mix" radios).
    pl_id = info.get("id") or ""
    if pl_id and not pl_id.startswith("RD"):
        with PLAYLISTS.lock:
            PLAYLISTS.data[pl_id] = {"url": info.get("webpage_url") or job.url, "title": pl_title,
                                     "folder": folder, "count": total - hidden, "new": len(new),
                                     "updated": time.strftime("%Y-%m-%d %H:%M")}
            PLAYLISTS.save()

    children = []
    for n, e in new:
        child = new_job(kind="track", source=job.source, opts=job.opts, parent=job.id,
                        url=e.get("url") or f"https://www.youtube.com/watch?v={e['id']}")
        # Songs are numbered by their place in the playlist, so the car plays them in order.
        make_track(child, child.url, e.get("title") or e.get("id"), folder, pl_title, n, total,
                   duration=e.get("duration"), video_id=e.get("id"))
        children.append(child.id)
    with LOCK:
        idx = ORDER.index(job.id) + 1 if job.id in ORDER else len(ORDER)
        ORDER[idx:idx] = children
    for cid in children:
        QUEUE.put(cid)


def song_meta(raw: dict, job: Job) -> tuple[str, str, str, str]:
    """(file title, tag title, artist, album). Uses YouTube Music's real
    song/artist/album info when it exists, otherwise the video title."""
    o = job.opts
    artists = raw.get("artists") or ([raw["artist"]] if raw.get("artist") else [])
    artist = strip_topic(artists[0] if artists else (raw.get("creator") or raw.get("uploader") or raw.get("channel")))
    track = raw.get("track")
    if track and artists:
        tag_title = display_title(track, o)
        file_title = display_title(f"{', '.join(strip_topic(a) for a in artists[:2])} - {track}", o)
    else:
        tag_title = file_title = display_title(raw.get("title") or job.title, o)
    album = job.album or raw.get("album") or job.folder or "YouTube"
    return file_title, tag_title, maybe_greeklish(artist, o), maybe_greeklish(album, o)


def download_track(job: Job) -> None:
    o = job.opts
    folder = job.folder
    skip = o.get("skip_done", True)
    if skip and in_history(folder, job.video_id):
        update(job, status="skipped", progress=100, message=M("already_before"))
        return

    tmp = WORK_DIR / job.id
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    update(job, status="looking", progress=1, message="")

    def on_progress(d: dict) -> None:
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total:
                update(job, status="downloading",
                       progress=max(job.progress, min(60.0, 2 + d.get("downloaded_bytes", 0) / total * 58)))

    ydl_opts = base_opts()
    ydl_opts.update({
        "format": "bestaudio/best",
        "outtmpl": str(tmp / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "writethumbnail": bool(o.get("cover", True)),
        "progress_hooks": [on_progress],
    })
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            # Look the video up once, then download from that same answer.
            raw = ydl.extract_info(job.url, download=False, process=False)
            # Links like 'watch?v=…&list=…' first answer "it's this video" – follow that.
            for _ in range(3):
                if raw.get("_type") != "url" or not raw.get("url"):
                    break
                raw = ydl.extract_info(raw["url"], ie_key=raw.get("ie_key"), download=False, process=False)
            if raw.get("_type") in ("playlist", "multi_video"):
                raise UserError("err_is_playlist")
            vid = raw.get("id") or job.video_id
            if skip and in_history(folder, vid):
                update(job, status="skipped", progress=100, message=M("already_before"), video_id=vid)
                return
            file_title, tag_title, artist, album = song_meta(raw, job)
            duration = float(raw.get("duration") or job.duration or 0)
            update(job, title=file_title, video_id=vid or "", duration=duration, status="downloading", progress=2)

            fname = safe_name(file_title)
            if job.track_no:
                fname = f"{job.track_no:0{max(2, len(str(job.track_total)))}d} - {fname}"
            final = out_dir() / folder / (fname + ".mp3")
            chapters = usable_chapters(raw) if o.get("split_chapters", True) else []
            if final.exists() and not chapters:
                update(job, status="skipped", progress=100, message=M("already_file"),
                       file=str(final.relative_to(out_dir())))
                add_history(folder, vid, file_title, [final.relative_to(out_dir()).as_posix()], job.track_no)
                return

            info = ydl.process_ie_result(raw, download=True)

        downloads = info.get("requested_downloads") or []
        audio = Path(downloads[0]["filepath"]) if downloads and downloads[0].get("filepath") else None
        if not audio or not audio.exists():
            raise UserError("err_download")
        thumb = next((p for p in tmp.iterdir() if p.suffix.lower() in (".webp", ".jpg", ".jpeg", ".png")), None)

        update(job, status="converting", progress=62)
        cover = make_cover(thumb, tmp) if o.get("cover", True) else None
        is_youtube = (info.get("extractor_key") or "").lower().startswith("youtube")
        talk = sponsor_segments(vid, duration) if (o.get("cut_talking", True) and is_youtube) else []

        if chapters:
            # A long compilation: one MP3 per chapter, in its own folder.
            sub = safe_name(display_title(info.get("title") or file_title, o), 60)
            rel_folder = f"{folder}/{sub}" if folder else sub
            (out_dir() / rel_folder).mkdir(parents=True, exist_ok=True)
            width = max(2, len(str(len(chapters))))
            files = []
            for i, (start, end, ch_title) in enumerate(chapters, 1):
                update(job, message=M("making_part", i=i, n=len(chapters)), progress=62 + 36 * (i - 1) / len(chapters))
                title = display_title(ch_title, o)
                dest = out_dir() / rel_folder / f"{i:0{width}d} - {safe_name(title)}.mp3"
                part = tmp / f"part{i}.mp3"
                cut = [(max(a, start) - start, min(b, end) - start) for a, b in talk if b > start and a < end]
                encode_mp3(audio, part, o, start=start, length=end - start, cut=cut, duration=end - start)
                tag_mp3(part, title, artist, display_title(info.get("title") or file_title, o), i, len(chapters), cover)
                shutil.move(str(part), dest)
                files.append(dest.relative_to(out_dir()).as_posix())
            add_history(folder, vid, file_title, files, job.track_no)
            update(job, status="done", progress=100, file=rel_folder,
                   message=M("split_done", n=len(chapters), folder=rel_folder))
            return

        if talk:
            update(job, message=M("cutting_talk", s=round(sum(b - a for a, b in talk))))
        part = tmp / "out.mp3"
        encode_mp3(audio, part, o, cut=talk, duration=duration)
        tag_mp3(part, tag_title, artist, album, job.track_no, job.track_total, cover)
        final.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(part), final)
        rel = final.relative_to(out_dir()).as_posix()
        add_history(folder, vid, file_title, [rel], job.track_no)
        update(job, status="done", progress=100, file=rel,
               message=M("done_file", file=rel, s=round(sum(b - a for a, b in talk))))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def worker() -> None:
    while True:
        jid = QUEUE.get()
        job = JOBS.get(jid)
        if not job or job.status == "cancelled":
            continue
        with GATE:
            if job.status == "cancelled":
                continue
            try:
                if job.kind == "resolve":
                    resolve(job)
                elif job.kind == "track":
                    download_track(job)
            except yt_dlp.utils.DownloadError as e:
                update(job, status="error", message=friendly_error(e))
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                update(job, status="error", message=friendly_error(e))


# --------------------------------------------------------------------------
# USB sticks
# --------------------------------------------------------------------------
COPY = {"running": False, "done": 0, "total": 0, "copied": 0, "skipped": 0, "current": "", "error": None, "drive": "", "finished": False}


def removable_drives() -> list[dict]:
    if sys.platform == "darwin":
        return mac_drives()
    if os.name != "nt":
        return []
    k32 = ctypes.windll.kernel32
    mask = k32.GetLogicalDrives()
    drives = []
    for i, letter in enumerate(string.ascii_uppercase):
        if not (mask >> i) & 1:
            continue
        root = f"{letter}:\\"
        if k32.GetDriveTypeW(root) != 2:  # DRIVE_REMOVABLE
            continue
        label = ctypes.create_unicode_buffer(261)
        fs = ctypes.create_unicode_buffer(261)
        if not k32.GetVolumeInformationW(root, label, 261, None, None, None, fs, 261):
            continue  # card reader with no card, etc.
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        drives.append({"root": root, "label": label.value or "USB drive", "fs": fs.value,
                       "free": usage.free, "total": usage.total})
    return drives


def mac_drives() -> list[dict]:
    """USB sticks and memory cards mounted under /Volumes (not the Mac's own
    disk, network drives or opened .dmg files)."""
    vols = Path("/Volumes")
    if not vols.is_dir():
        return []
    root_dev = os.stat("/").st_dev
    drives = []
    for v in sorted(vols.iterdir()):
        try:
            if v.name.startswith(".") or not v.is_dir() or os.stat(v).st_dev == root_dev:
                continue
            r = subprocess.run(["diskutil", "info", "-plist", str(v)], capture_output=True, timeout=5)  # noqa: S607
            info = plistlib.loads(r.stdout) if r.returncode == 0 else {}
        except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ValueError):
            continue
        external = info.get("RemovableMediaOrExternalDevice") or info.get("Ejectable") or not info.get("Internal", True)
        virtual = info.get("VirtualOrPhysical") == "Virtual" or "Image" in str(info.get("BusProtocol", ""))
        if not info or not external or virtual or info.get("WritableVolume") is False:
            continue
        try:
            usage = shutil.disk_usage(v)
        except OSError:
            continue
        fs = str(info.get("FilesystemName") or info.get("FilesystemType") or "")
        fs = "FAT32" if "FAT32" in fs.upper() else "exFAT" if "EXFAT" in fs.upper() else fs
        drives.append({"root": str(v), "label": v.name, "fs": fs, "free": usage.free, "total": usage.total})
    return drives


def copy_to_usb(root: str) -> None:
    src = out_dir()
    try:
        # Many car radios play songs in the order they were copied, not by
        # name, so copy folder by folder in alphabetical order.
        files = sorted(src.rglob("*.mp3"), key=lambda p: [x.lower() for x in p.relative_to(src).parts])
        COPY.update(total=len(files))
        for f in files:
            rel = f.relative_to(src)
            dest = Path(root) / rel
            COPY["current"] = str(rel)
            if dest.exists() and dest.stat().st_size == f.stat().st_size:
                COPY["skipped"] += 1
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(f, dest)
                COPY["copied"] += 1
            COPY["done"] += 1
    except OSError as e:
        COPY["error"] = M("usb_full") if getattr(e, "winerror", None) == 112 or e.errno == 28 else M("err_other", text=str(e))
    finally:
        COPY.update(running=False, finished=True, current="")


# --------------------------------------------------------------------------
# Web server
# --------------------------------------------------------------------------
app = Flask(__name__, static_folder=None)

YOUTUBE_URL = re.compile(r"^(https?://)?([\w-]+\.)*(youtube\.com|youtu\.be|youtube-nocookie\.com)/", re.I)
VIDEO_ID = re.compile(r"(?:youtube(?:-nocookie)?\.com/(?:watch\?(?:[^#]*?&)?v=|shorts/|live/|embed/|v/)"
                      r"|youtu\.be/)([\w-]{11})", re.I)


@app.before_request
def guard():
    # Only answer this computer's browser, and block other websites from
    # sending commands to the app.
    host = (request.host or "").split(":")[0]
    if host not in ("127.0.0.1", "localhost"):
        abort(403)
    if request.method == "POST" and request.headers.get("X-App") != "1":
        abort(403)


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


def playlists_list() -> list[dict]:
    with PLAYLISTS.lock:
        return sorted(({"id": k, **v} for k, v in PLAYLISTS.data.items()), key=lambda p: p["title"].lower())


@app.get("/api/state")
def state():
    with LOCK:
        jobs = [asdict(JOBS[j]) for j in ORDER if j in JOBS]
    for j in jobs:
        j.pop("opts", None)
    return jsonify(jobs=jobs, copy=COPY, output_dir=str(out_dir()), parallel=GATE.limit(),
                   playlists=playlists_list(), history=len(HISTORY.data),
                   ytdlp=YTDLP_VERSIONS.get("yt-dlp") or yt_dlp.version.__version__,
                   update_ready=UPDATE_STATUS.get("ready", ""),
                   app_version=APP_VERSION, app_update=selfupdate.STATE, window=bool(WINDOW))


@app.post("/api/app-update")
def app_update():
    """Install the newer Tragoudakia from GitHub (or say where to get it)."""
    if busy():
        return jsonify(error=M("err_update_busy")), 409
    if not selfupdate.STATE["can_install"]:
        return jsonify(open=selfupdate.STATE["page"])
    selfupdate.install(quit_app)
    return jsonify(ok=True)


def quit_app() -> None:
    """Close the window and end the app (used after an update)."""
    threading.Timer(1.5, lambda: os._exit(0)).start()  # even if the window is slow to close
    if WINDOW:
        try:
            WINDOW[0].destroy()
        except Exception:  # noqa: BLE001
            pass


def busy() -> bool:
    """True while songs are still waiting or being made."""
    with LOCK:
        return any(j.status not in ("done", "skipped", "error", "cancelled") for j in JOBS.values())


def read_opts(data: dict) -> dict:
    folder = str(data.get("folder", "")).strip()
    volume = data.get("volume", "even")
    if volume not in ("off", "even", "car", "soft"):
        volume = "even"
    if volume == "even" and data.get("car_mode"):  # older saved settings
        volume = "car"
    return {
        "quality": str(data.get("quality", "192")),
        "cover": bool(data.get("cover", True)),
        "volume": volume,
        "car_mode": volume == "car",
        "cut_talking": bool(data.get("cut_talking", True)),
        "split_chapters": bool(data.get("split_chapters", True)),
        "skip_done": bool(data.get("skip_done", True)),
        "clean_titles": bool(data.get("clean_titles", True)),
        "whole_playlist": bool(data.get("whole_playlist", False)),
        "greeklish": bool(data.get("greeklish", False)),
        "trim_silence": bool(data.get("trim_silence", True)),
        "folder": safe_name(folder, 60) if folder else "",
    }


def add_line(line: str, opts: dict) -> None:
    if YOUTUBE_URL.match(line):
        url = line if line.lower().startswith("http") else "https://" + line
        m = VIDEO_ID.search(url)
        if m and not (opts["whole_playlist"] and re.search(r"[?&]list=", url)):
            # A single YouTube video: go straight to downloading (one lookup only).
            enqueue(new_job(kind="track", source=line, url=url, opts=opts, title=line, video_id=m.group(1),
                            folder=opts["folder"], album=opts["folder"]))
            return
    elif re.match(r"^https?://", line, re.I):
        url = line
    else:
        url = "ytsearch1:" + line  # plain words -> search YouTube, take the top result
    enqueue(new_job(kind="resolve", source=line, url=url, opts=opts, title=line))


@app.post("/api/add")
def add():
    data = request.get_json(force=True) or {}
    lines = [l.strip() for l in str(data.get("text", "")).splitlines() if l.strip()]
    opts = read_opts(data)
    for line in lines[:500]:
        add_line(line, opts)
    return jsonify(added=min(len(lines), 500))


@app.get("/api/search")
def search():
    q = request.args.get("q", "").strip()[:200]
    if not q:
        return jsonify(results=[])
    o = base_opts()
    o["extract_flat"] = "in_playlist"
    try:
        with yt_dlp.YoutubeDL(o) as ydl:
            info = ydl.extract_info(f"ytsearch8:{q}", download=False)
    except Exception as e:  # noqa: BLE001
        return jsonify(error=friendly_error(e)), 502
    results = []
    for e in info.get("entries") or []:
        if not e or not re.fullmatch(r"[\w-]{11}", e.get("id") or ""):
            continue
        results.append({
            "id": e["id"], "title": e.get("title") or e["id"],
            "channel": strip_topic(e.get("channel") or e.get("uploader") or ""),
            "duration": e.get("duration"), "views": e.get("view_count"),
            "url": f"https://www.youtube.com/watch?v={e['id']}",
            "thumb": f"https://i.ytimg.com/vi/{e['id']}/mqdefault.jpg",
        })
    return jsonify(results=results)


@app.post("/api/playlists/update")
def playlists_update():
    data = request.get_json(force=True) or {}
    wanted = data.get("id")
    opts = read_opts(data)
    n = 0
    for p in playlists_list():
        if wanted and p["id"] != wanted:
            continue
        o = dict(opts, folder=p["folder"], whole_playlist=True, skip_done=True)
        enqueue(new_job(kind="resolve", source=p["url"], url=p["url"], opts=o, title=p["title"], message=M("checking")))
        n += 1
    return jsonify(queued=n)


@app.post("/api/playlists/remove")
def playlists_remove():
    pid = (request.get_json(force=True) or {}).get("id")
    with PLAYLISTS.lock:
        PLAYLISTS.data.pop(pid, None)
        PLAYLISTS.save()
    return jsonify(ok=True)


@app.post("/api/history/clear")
def history_clear():
    with HISTORY.lock:
        HISTORY.data.clear()
        HISTORY.save()
    return jsonify(ok=True)


@app.post("/api/retry")
def retry():
    jid = (request.get_json(force=True) or {}).get("id")
    job = JOBS.get(jid)
    if job and job.status in ("error", "cancelled"):
        update(job, status="queued", message="", progress=0)
        QUEUE.put(job.id)
    return jsonify(ok=True)


@app.post("/api/clear")
def clear():
    finished = {"done", "skipped", "error", "cancelled"}
    with LOCK:
        keep = []
        for jid in ORDER:
            j = JOBS[jid]
            if j.status in finished:
                JOBS.pop(jid)
            else:
                keep.append(jid)
        # Remove playlist header rows whose songs are all cleared.
        parents = {JOBS[j].parent for j in keep}
        final = []
        for jid in keep:
            if JOBS[jid].kind == "playlist" and jid not in parents:
                JOBS.pop(jid)
            else:
                final.append(jid)
        ORDER[:] = final
    return jsonify(ok=True)


@app.post("/api/cancel")
def cancel():
    with LOCK:
        for j in JOBS.values():
            if j.status == "queued":
                j.status, j.message = "cancelled", ""
    return jsonify(ok=True)


@app.get("/api/settings")
def get_settings():
    return jsonify(output_dir=str(out_dir()), parallel=GATE.limit())


@app.post("/api/settings")
def set_settings():
    data = request.get_json(force=True) or {}
    if "parallel" in data:
        try:
            SETTINGS.data["parallel"] = max(1, min(MAX_PARALLEL, int(data["parallel"])))
        except (TypeError, ValueError):
            return jsonify(error=M("err_number")), 400
        with GATE.cond:
            GATE.cond.notify_all()
    if data.get("lang") in ("el", "en"):
        SETTINGS.data["lang"] = data["lang"]
        if WINDOW:
            try:
                WINDOW[0].set_title(T("name"))
            except Exception:  # noqa: BLE001
                pass
    if "output_dir" in data:
        path = str(data.get("output_dir", "")).strip()
        if not path:
            return jsonify(error=M("err_need_folder")), 400
        try:
            Path(path).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return jsonify(error=M("err_folder", text=str(e))), 400
        SETTINGS.data["output_dir"] = str(Path(path).resolve())
    SETTINGS.save()
    return jsonify(output_dir=str(out_dir()), parallel=GATE.limit())


@app.post("/api/pick-folder")
def pick_folder():
    if WINDOW:
        import webview
        try:
            picked = WINDOW[0].create_file_dialog(webview.FileDialog.FOLDER, directory=str(out_dir()))
        except Exception as e:  # noqa: BLE001
            return jsonify(error=M("err_picker", text=str(e))), 500
        if picked:
            SETTINGS.data["output_dir"] = str(Path(picked[0]).resolve())
            SETTINGS.save()
        return jsonify(output_dir=str(out_dir()))
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askdirectory(initialdir=str(out_dir()), title=T("pick"))
        root.destroy()
    except Exception as e:  # noqa: BLE001
        return jsonify(error=M("err_picker", text=str(e))), 500
    if chosen:
        SETTINGS.data["output_dir"] = str(Path(chosen).resolve())
        SETTINGS.save()
    return jsonify(output_dir=str(out_dir()))


@app.post("/api/open-folder")
def open_folder():
    rel = str((request.get_json(force=True) or {}).get("folder", ""))
    base = out_dir().resolve()
    target = (base / rel).resolve()
    if not target.is_relative_to(base) or not target.exists():
        target = base
    if os.name == "nt":
        os.startfile(target)  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])  # noqa: S603, S607
    else:
        subprocess.Popen(["xdg-open", str(target)])  # noqa: S603, S607
    return jsonify(ok=True)


@app.get("/api/library")
def library():
    base = out_dir()
    folders: dict[str, list] = {}
    for f in sorted(base.rglob("*.mp3"), key=lambda p: [x.lower() for x in p.relative_to(base).parts]):
        rel = f.relative_to(base)
        folder = rel.parent.as_posix() if str(rel.parent) != "." else ""
        folders.setdefault(folder, []).append({"name": f.stem, "path": rel.as_posix(), "size": f.stat().st_size})
    return jsonify(folders=[{"folder": k, "songs": v} for k, v in folders.items()])


@app.get("/api/file/<path:rel>")
def file(rel: str):
    return send_from_directory(out_dir(), rel)


def song_path(rel: str) -> Path | None:
    """A song inside the output folder, or None (never outside it)."""
    base = out_dir().resolve()
    target = (base / rel).resolve()
    if target.suffix.lower() != ".mp3" or not target.is_relative_to(base) or not target.is_file():
        return None
    return target


@app.get("/api/cover/<path:rel>")
def cover(rel: str):
    """The picture inside an MP3, for the song list."""
    target = song_path(rel)
    try:
        pics = ID3(target).getall("APIC") if target else []
    except Exception:  # noqa: BLE001
        pics = []
    if not pics:
        abort(404)
    resp = app.response_class(pics[0].data, mimetype=pics[0].mime or "image/jpeg")
    resp.headers["Cache-Control"] = "max-age=86400"
    return resp


@app.post("/api/delete")
def delete_song():
    """Move one song to the Recycle Bin / Trash (it can be restored from there)."""
    rel = str((request.get_json(force=True) or {}).get("path", ""))
    target = song_path(rel)
    if not target:
        return jsonify(error=M("err_not_found")), 404
    from send2trash import send2trash
    try:
        send2trash(str(target))
    except Exception as e:  # noqa: BLE001
        return jsonify(error=M("err_other", text=str(e))), 500
    # Forget it was downloaded, so it can be downloaded again later.
    rel_posix = target.relative_to(out_dir().resolve()).as_posix()
    with HISTORY.lock:
        for k in [k for k, v in HISTORY.data.items() if rel_posix in (v.get("files") or [])]:
            HISTORY.data.pop(k)
        HISTORY.save()
    # Remove the folder too if that was its last song.
    folder = target.parent
    try:
        if folder != out_dir().resolve() and not any(folder.iterdir()):
            folder.rmdir()
    except OSError:
        pass
    return jsonify(ok=True)


@app.get("/api/drives")
def drives():
    return jsonify(drives=removable_drives())


@app.post("/api/usb-copy")
def usb_copy():
    root = str((request.get_json(force=True) or {}).get("root", ""))
    if COPY["running"]:
        return jsonify(error=M("err_copy_busy")), 409
    if root not in {d["root"] for d in removable_drives()}:
        return jsonify(error=M("err_usb_missing")), 400
    COPY.update(running=True, finished=False, done=0, total=0, copied=0, skipped=0, current="", error=None, drive=root)
    threading.Thread(target=copy_to_usb, args=(root,), daemon=True).start()
    return jsonify(ok=True)


def already_running() -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, PORT)) == 0


WINDOW: list = []  # the app's own window, when it has one


def start_server() -> None:
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    out_dir()
    for _ in range(MAX_PARALLEL):
        threading.Thread(target=worker, daemon=True).start()
    if FROZEN:
        updater.check_in_background(UPDATES_DIR, YTDLP_VERSIONS, UPDATE_STATUS)
        selfupdate.cleanup_old()
    selfupdate.check()
    from werkzeug.serving import make_server
    # Python's web server looks up this computer's network name as it starts,
    # which can take half a minute on a Mac. It isn't needed, so skip it.
    real_getfqdn, socket.getfqdn = socket.getfqdn, lambda name="": name or HOST
    try:
        server = make_server(HOST, PORT, app, threaded=True)
    finally:
        socket.getfqdn = real_getfqdn
    threading.Thread(target=server.serve_forever, daemon=True).start()


def open_window(url: str) -> bool:
    """Show the app in its own window (Microsoft Edge WebView2 on Windows,
    WebKit on Mac). Returns False if that isn't possible."""
    try:
        import webview
    except ImportError:
        return False
    window = webview.create_window(
        T("name"), url, width=1180, height=880, min_size=(420, 560),
        background_color="#0f1115", text_select=True)
    WINDOW.append(window)

    def closing():
        if not busy():
            return True
        return window.create_confirmation_dialog(
            T("name"), T("close"))
    window.events.closing += closing
    try:
        icon = RES_DIR / "icon.ico"
        webview.start(icon=str(icon) if icon.exists() else None, private_mode=False,
                      storage_path=str(DATA_DIR / "webview"))
    except Exception:  # noqa: BLE001  (no WebView2: fall back to the browser)
        WINDOW.clear()
        return False
    return True


def self_test(report: str | None) -> int:
    """Check that the packaged app has everything it needs: run by the GitHub
    build on Windows and Mac before a version is published.
    Usage: Tragoudakia --selftest result.json   (exit code 0 = all good)"""
    from mutagen.mp3 import MP3
    results: dict[str, str] = {}
    tmp = WORK_DIR / "selftest"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)

    def check(name, fn):
        try:
            results[name] = str(fn() or "ok")
        except Exception as e:  # noqa: BLE001
            results[name] = f"FAIL: {e!r}"

    def tool_version(exe):
        r = subprocess.run([exe, "--version"] if "deno" in str(exe) else [exe, "-version"],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr[-300:]
        return r.stdout.splitlines()[0]

    def song():
        # 1 s of silence + 3 s of a quiet tone + 1 s of silence: the MP3 should
        # come out about 3.7 s long (silence cut) and loud (volume levelled).
        wav, mp3 = tmp / "tone.wav", tmp / "Δοκιμή.mp3"
        run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=440:duration=3,volume=-25dB,adelay=1000,apad=pad_dur=1",
                    "-ac", "2", str(wav)])
        encode_mp3(wav, mp3, read_opts({}), duration=5)
        run_ffmpeg(["-f", "lavfi", "-i", "color=c=orange:s=1280x720", "-frames:v", "1", str(tmp / "thumb.png")])
        cover = make_cover(tmp / "thumb.png", tmp)
        assert cover, "no cover"
        tag_mp3(mp3, "Τραγουδάκι δοκιμής", "Καλλιτέχνης", "Άλμπουμ", 1, 2, cover)
        tags, length = ID3(mp3), MP3(mp3).info.length
        assert str(tags["TIT2"]) == "Τραγουδάκι δοκιμής", tags["TIT2"]
        assert 3.2 < length < 4.2, f"length {length:.2f}"  # 3 s + the 0.7 s kept on purpose
        levels = analyse(["-i", str(mp3)], [], False, True, length)
        assert -13.5 < levels["lufs"] < -9, levels
        return f"{length:.2f} s, {levels['lufs']:.1f} LUFS"

    def window():
        import webview  # noqa: F401
        if sys.platform == "darwin":
            import webview.platforms.cocoa  # noqa: F401
        elif os.name == "nt":
            import webview.platforms.edgechromium  # noqa: F401

    check("ffmpeg", lambda: tool_version(FFMPEG))
    check("deno", lambda: tool_version(shutil.which("deno") or "deno"))
    check("yt-dlp", lambda: (__import__("yt_dlp_ejs"), yt_dlp.version.__version__)[1])
    check("song", song)
    check("send2trash", lambda: __import__("send2trash") and "ok")
    check("window", window)
    check("usb", lambda: f"{len(removable_drives())} drive(s)")
    check("data", lambda: str(DATA_DIR))
    shutil.rmtree(tmp, ignore_errors=True)
    ok = not any(v.startswith("FAIL") for v in results.values())
    text = json.dumps({"version": APP_VERSION, "ok": ok, **results}, ensure_ascii=False, indent=2)
    if report:
        Path(report).write_text(text, encoding="utf-8")
    elif sys.stdout:
        print(text, flush=True)
    return 0 if ok else 1


def main() -> None:
    if "--selftest" in sys.argv:
        i = sys.argv.index("--selftest")
        os._exit(self_test(sys.argv[i + 1] if len(sys.argv) > i + 1 else None))
    url = f"http://{HOST}:{PORT}/"
    use_browser = "--browser" in sys.argv or "--no-browser" in sys.argv
    if "--after-update" in sys.argv:
        # Started by the old version, which is closing: wait until it has.
        for _ in range(40):
            if not already_running():
                break
            time.sleep(0.5)
    if already_running():
        # A second double-click: show the one that is already running.
        if use_browser or not open_window(url):
            webbrowser.open(url)
        return
    start_server()
    if not use_browser and open_window(url):
        return  # the window was closed: the app ends
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    print("=" * 60)
    print(f"  Tragoudakia is running at {url}")
    print(f"  Songs are saved to: {out_dir()}")
    print("  Keep this window open while you use it. Close it to stop.")
    print("=" * 60)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
