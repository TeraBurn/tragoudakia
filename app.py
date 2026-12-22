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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

import discover
import selfupdate
import trip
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
SOUNDS_FILE = DATA_DIR / "sounds.json"
FOUND_FILE = DATA_DIR / "found.json"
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
from flask import Flask, abort, jsonify, redirect, request, send_from_directory  # noqa: E402
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, TPE2, TRCK, ID3NoHeaderError  # noqa: E402
from mutagen.mp3 import MP3  # noqa: E402
from mutagen.mp4 import MP4  # noqa: E402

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
            saved = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                self.data.update(saved)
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
# song path -> {"size", "dur", "sound"}: what each song sounds like, for "Make a trip".
SOUNDS = JsonStore(SOUNDS_FILE)
# What discover.py learned about songs: which video it is, whether it has swearing.
FOUND = JsonStore(FOUND_FILE)


def out_dir() -> Path:
    """Where songs are saved. If the chosen folder can't be reached (it is on a
    USB stick that was pulled out, say), the usual folder is used until it's back."""
    p = Path(SETTINGS.data["output_dir"])
    try:
        p.mkdir(parents=True, exist_ok=True)
        return p
    except OSError:
        DEFAULT_OUT.mkdir(parents=True, exist_ok=True)
        return DEFAULT_OUT


def missing_dir() -> str:
    """The chosen folder, if it can't be reached right now."""
    p = Path(SETTINGS.data["output_dir"])
    return "" if out_dir() == p else str(p)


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


def is_video(opts: dict) -> bool:
    return opts.get("format") == "mp4"


def history_id(opts: dict, video_id: str | None) -> str | None:
    """Having the MP3 doesn't count as having the video, and the other way round."""
    return f"{video_id}.{opts.get('height') or 'best'}" if video_id and is_video(opts) else video_id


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
FADE_IN, FADE_OUT = 1.0, 3.0   # seconds, when "smooth start and end" is on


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
        result["lead"], result["tail"], result["total"] = lead, tail, total

    if loudness:
        i = re.findall(r"I:\s+(-?[\d.]+|-inf) LUFS", err)
        pk = re.findall(r"Peak:\s+(-?[\d.]+|-inf) dBFS", err)
        if i and pk and i[-1] != "-inf" and pk[-1] != "-inf" and float(i[-1]) > -70:
            result["lufs"], result["peak"] = float(i[-1]), float(pk[-1])
    return result


def volume_filters(info: dict, target: tuple[float, float] | None) -> list[str]:
    """Filters that bring a measured song (see `analyse`) to the target loudness."""
    if not target or "lufs" not in info:
        return []
    gain = target[0] - info["lufs"]
    over = info["peak"] + gain - target[1]
    if over > MAX_LIMIT_DB:          # very peaky song: don't squash it, just play it a bit quieter
        gain -= over - MAX_LIMIT_DB
    chain = [f"volume={gain:.2f}dB"]
    if info["peak"] + gain > target[1]:
        chain.append(f"alimiter=limit={10 ** (target[1] / 20):.4f}:attack=5:release=50:level=false")
    return chain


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
    total = info.get("total") or duration
    # Car mode changes loudness, so measure loudness after it.
    if target and car:
        info.update({k: v for k, v in analyse(inputs, chain + car, False, True, duration).items()})

    if info.get("lead") or info.get("tail"):
        trim_f = f"atrim=start={info['lead']:.3f}" + (f":end={info['tail']:.3f}" if info.get("tail") else "")
        chain += [trim_f, "asetpts=N/SR/TB"]
    chain += car
    chain += volume_filters(info, target)
    if opts.get("fade"):
        final_length = (info.get("tail") or total) - info.get("lead", 0.0)
        if final_length > 20:
            chain.append(f"afade=t=in:d={FADE_IN},afade=t=out:st={final_length - FADE_OUT:.3f}:d={FADE_OUT}")

    quality = str(opts.get("quality", "192"))
    if quality not in ("128", "192", "256", "320"):
        quality = "192"
    args = [*inputs, "-map", "0:a:0", "-map_metadata", "-1", "-map_chapters", "-1"]
    if chain:
        args += ["-af", ",".join(chain)]
    args += ["-ar", "44100", "-c:a", "libmp3lame", "-b:a", f"{quality}k", "-id3v2_version", "3", str(dst)]
    run_ffmpeg(args)


def make_cover(thumb: Path | None, tmp: Path, wide: bool = False) -> bytes | None:
    """Square 500x500 JPEG cover (YouTube pictures are wide with black bars).
    `wide` keeps the picture's shape, for videos."""
    if not thumb:
        return None
    out = tmp / "cover.jpg"
    shape = "scale=640:-2:flags=lanczos" if wide else "crop='min(iw,ih)':'min(iw,ih)',scale=500:500:flags=lanczos"
    try:
        run_ffmpeg(["-i", str(thumb), "-vf", shape,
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


# --------------------------------------------------------------------------
# Videos (MP4)
# --------------------------------------------------------------------------
VIDEO_HEIGHTS = (480, 720, 1080, 1440, 2160, 4320)  # what can be asked for; 0 = the best the video has


def video_lines(f: dict) -> int:
    """1080 for a "1080p" picture. Widescreen films (1920x804) and vertical
    videos (1080x1920) count by what they are sold as, not by their height."""
    w, h = int(f.get("width") or 0), int(f.get("height") or 0)
    return max(min(w, h), round(max(w, h) * 9 / 16)) if w and h else h


def lines_label(lines: int) -> str:
    """2160 -> '4K', 1080 -> '1080p'."""
    if not lines:
        return ""
    near = min((144, 240, 360, *VIDEO_HEIGHTS), key=lambda x: abs(x - lines))
    return {2160: "4K", 4320: "8K"}.get(near, f"{near}p")


def pick_video(formats: list[dict], lines: int, keep_audio: bool) -> tuple[dict, dict | None]:
    """The best picture up to the wanted size (0 = no limit), and the sound to
    go with it (None if the picture comes with sound). `formats` are sorted
    from worst to best by yt-dlp."""
    pictures = [(i, f) for i, f in enumerate(formats)
                if f.get("vcodec") != "none" and f.get("ext") != "mhtml" and f.get("protocol") != "mhtml"]
    # Not the larger sizes that YouTube makes up itself by enlarging a small video.
    pictures = [x for x in pictures if "AI-upscaled" not in (x[1].get("format_note") or "")] or pictures
    if not pictures:
        raise UserError("err_no_video")
    sizes = {video_lines(f) for _, f in pictures}
    best = max((x for x in sizes if not lines or x <= lines * 1.05), default=min(sizes))

    def score(x: tuple[int, dict]):
        i, f = x
        codec = f.get("vcodec") or ""
        # H.264 plays on every device, so it wins when it exists (YouTube has it up to 1080p).
        return (f.get("dynamic_range") in (None, "SDR"), codec.startswith(("avc", "h264")),
                "m3u8" not in (f.get("protocol") or ""), f.get("acodec") == "none", f.get("fps") or 0, i)

    picture = max(((i, f) for i, f in pictures if video_lines(f) == best), key=score)[1]
    if picture.get("acodec") != "none":
        return picture, None
    sounds = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") != "none" and f.get("ext") != "mhtml"]
    direct = [f for f in sounds if "m3u8" not in (f.get("protocol") or "")] or sounds
    if keep_audio:  # the sound goes in untouched, so it must be one that MP4 players know
        direct = [f for f in direct if (f.get("acodec") or "").startswith("mp4a")] or direct
    return picture, (direct[-1] if direct else None)


def make_mp4(picture: Path, sound: Path | None, dst: Path, opts: dict, *, title: str = "", artist: str = "",
             album: str = "", no: int = 0, cover: Path | None = None, duration: float = 0) -> None:
    """Join picture and sound in an MP4. The picture is kept exactly as it is
    on YouTube; only the sound is worked on (same volume for all)."""
    has_sound = sound is not None
    chain: list[str] = []
    target = VOLUME_TARGETS.get(opts.get("volume", "off"))
    if has_sound and target:
        chain = [CAR_FILTER] if opts.get("car_mode") else []
        chain += volume_filters(analyse(["-i", str(sound)], chain, False, True, duration), target)
    inputs, maps = ["-i", str(picture)], ["-map", "0:v:0"]
    n = 1
    if has_sound:
        if sound != picture:
            inputs += ["-i", str(sound)]
            n += 1
        maps += ["-map", f"{n - 1}:a:0"]
    if cover:
        inputs += ["-i", str(cover)]
        maps += ["-map", f"{n}:v:0"]
    out = ["-disposition:v:1", "attached_pic", "-c:v:1", "copy"] if cover else []
    if chain:
        out += ["-af", ",".join(chain), "-ar", "48000"]
    # "Copy" only works if the sound is already the kind MP4 uses; YouTube's m4a is.
    out += ["-c:a", "copy" if not chain and sound and sound.suffix in (".m4a", ".mp4") else "aac", "-b:a", "192k"]
    out += ["-map_metadata", "-1", "-map_chapters", "-1", "-movflags", "+faststart"]
    for key, value in {"title": title, "artist": artist, "album": album, "track": str(no or "")}.items():
        if value:
            out += ["-metadata", f"{key}={value}"]
    try:
        run_ffmpeg([*inputs, *maps, "-c:v:0", "copy", *out, str(dst)])
    except UserError:
        # A kind of video that can't go in an MP4 as it is (rare, other sites): convert it.
        run_ffmpeg([*inputs, *maps, "-c:v:0", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                    *out, str(dst)])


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
    name: str = ""            # song name to use instead of the video's title (ready-made collections)
    fallback: str = ""        # what to search for if the video has disappeared
    instead_of: str = ""      # the video that had disappeared, once another one has taken its place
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
    "el": {"name": "Τραγουδάκια", "part": "Μέρος", "trip": "Ταξίδι", "playlist": "Λίστα", "pick": "Πού να αποθηκεύονται τα MP3;",
           "close": "Φτιάχνονται ακόμα τραγούδια. Να κλείσει; Όσα δεν τελείωσαν θα χαθούν."},
    "en": {"name": "Tragoudakia", "part": "Part", "trip": "Trip", "playlist": "Playlist", "pick": "Where should the MP3s be saved?",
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
    if "live event will begin" in low or "premieres in" in low or "premiere will begin" in low:
        return M("err_live")
    if any(x in low for x in ("video unavailable", "is unavailable", "not available", "no longer available", "been removed", "been terminated")):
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
        # For a collection's song take one of normal length, not "1 hour of songs".
        e = next((v for v in videos if not unavailable(v) and v.get("id") != (job.instead_of or None)
                  and (not job.name or 30 <= (v.get("duration") or 0) <= 900)),
                 None if job.name else videos[0])
        if not e:
            raise UserError("err_search_none")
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
           if not unavailable(e) and not (skip and in_history(folder, history_id(job.opts, e.get("id"))))]
    already = total - hidden - len(new)

    msg = M("pl_summary", songs=total - hidden, new=len(new), already=already, hidden=hidden)
    update(job, kind="playlist", status="playlist", title=pl_title, folder=folder, message=msg, track_total=total)

    # Remember real playlists so they can be updated later (not YouTube "Mix" radios).
    pl_id = info.get("id") or ""
    if pl_id and not pl_id.startswith("RD"):
        with PLAYLISTS.lock:
            video = is_video(job.opts)
            PLAYLISTS.data[pl_id + (".mp4" if video else "")] = {
                "url": info.get("webpage_url") or job.url, "title": pl_title, "folder": folder,
                "count": total - hidden, "new": len(new), "updated": time.strftime("%Y-%m-%d %H:%M"),
                **({"format": "mp4", "height": job.opts.get("height", 0)} if video else {})}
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
    video = is_video(o)
    base = out_dir()   # stays the same until this song is finished
    if skip and in_history(folder, history_id(o, job.video_id)):
        update(job, status="skipped", progress=100, message=M("already_before"))
        return

    tmp = WORK_DIR / job.id
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    update(job, status="looking", progress=1, message="")

    def on_progress(d: dict) -> None:
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            got = d.get("downloaded_bytes", 0)
            if video:  # two files: the picture and the sound
                got_of[d.get("filename")] = got
                got, total = sum(got_of.values()), max(total, sizes["total"])
            if total:
                update(job, status="downloading",
                       progress=max(job.progress, min(span, 2 + got / total * (span - 2))))

    span = 85.0 if video else 60.0     # how much of the bar is for downloading
    got_of: dict = {}
    sizes = {"total": 0}
    picked: list[dict] = []

    def choose_video(ctx: dict):
        picture, sound = pick_video(ctx["formats"], o.get("height", 0), o.get("volume") == "off")
        picked[:] = [picture, sound] if sound else [picture]
        return iter(picked)

    ydl_opts = base_opts()
    ydl_opts.update({
        "format": "bestaudio/best",
        "outtmpl": str(tmp / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "writethumbnail": bool(o.get("cover", True)),
        "progress_hooks": [on_progress],
    })
    if video:
        ydl_opts.update(format=choose_video, outtmpl=str(tmp / "%(id)s.f%(format_id)s.%(ext)s"), writethumbnail=True)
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
            if raw.get("is_live") or raw.get("live_status") in ("is_live", "is_upcoming"):
                raise UserError("err_live")   # it would go on downloading for as long as the broadcast lasts
            vid = raw.get("id") or job.video_id
            if skip and in_history(folder, history_id(o, vid)):
                update(job, status="skipped", progress=100, message=M("already_before"), video_id=vid)
                return
            file_title, tag_title, artist, album = song_meta(raw, job)
            if job.name:
                file_title = tag_title = maybe_greeklish(job.name, o)
            duration = float(raw.get("duration") or job.duration or 0)
            update(job, title=file_title, video_id=vid or "", duration=duration, status="downloading", progress=2)

            fname = safe_name(file_title)
            if job.track_no:
                fname = f"{job.track_no:0{max(2, len(str(job.track_total)))}d} - {fname}"
            final = base / folder / (fname + ".mp3")
            chapters = usable_chapters(raw) if o.get("split_chapters", True) and not video else []
            longest = int(o.get("max_minutes") or 0)
            if longest and duration > longest * 60 and not chapters and not job.name:
                update(job, status="skipped", progress=100, message=M("too_long", m=round(duration / 60), max=longest))
                return
            if video:
                # See which sizes it has first: the size goes in the file's name.
                raw = ydl.process_ie_result(raw, download=False)
                if not picked:
                    raise UserError("err_no_video")
                label = lines_label(video_lines(picked[0]))
                final = base / folder / (fname + (f" ({label})" if label else "") + ".mp4")
                sizes["total"] = sum(f.get("filesize") or f.get("filesize_approx") or 0 for f in picked)
            if final.exists() and not chapters:
                update(job, status="skipped", progress=100, message=M("already_file"),
                       file=str(final.relative_to(base)))
                add_history(folder, history_id(o, vid), file_title, [final.relative_to(base).as_posix()], job.track_no)
                return

            for place in {WORK_DIR, base} if sizes["total"] else ():
                if shutil.disk_usage(place).free < sizes["total"] * 2 + 300_000_000:
                    raise UserError("err_space", gb=round((sizes["total"] * 2 + 300_000_000) / 1e9, 1))
            info = ydl.process_ie_result(raw, download=True)

        downloads = info.get("requested_downloads") or []
        audio = Path(downloads[0]["filepath"]) if downloads and downloads[0].get("filepath") else None
        if not audio or not audio.exists():
            raise UserError("err_download")
        thumb = next((p for p in tmp.iterdir() if p.suffix.lower() in (".webp", ".jpg", ".jpeg", ".png")), None)

        if video:
            update(job, status="converting", progress=88)
            files = [Path(d["filepath"]) for d in downloads]
            sound = files[1] if len(files) > 1 else files[0] if picked[0].get("acodec") != "none" else None
            has_cover = make_cover(thumb, tmp, wide=True)
            part = tmp / "out.mp4"
            make_mp4(files[0], sound, part, o, title=tag_title, artist=artist, album=album, no=job.track_no,
                     cover=tmp / "cover.jpg" if has_cover else None, duration=duration)
            final.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(part), final)
            rel = final.relative_to(base).as_posix()
            add_history(folder, history_id(o, vid), file_title, [rel], job.track_no)
            wanted = o.get("height", 0)
            less = bool(wanted and video_lines(picked[0]) < wanted * .9)
            update(job, status="done", progress=100, file=rel, message=M("done_video", file=rel, q=label, less=less))
            return

        update(job, status="converting", progress=62)
        cover = make_cover(thumb, tmp) if o.get("cover", True) else None
        is_youtube = (info.get("extractor_key") or "").lower().startswith("youtube")
        talk = sponsor_segments(vid, duration) if (o.get("cut_talking", True) and is_youtube) else []

        if chapters:
            # A long compilation: one MP3 per chapter, in its own folder.
            sub = safe_name(display_title(info.get("title") or file_title, o), 60)
            rel_folder = f"{folder}/{sub}" if folder else sub
            (base / rel_folder).mkdir(parents=True, exist_ok=True)
            width = max(2, len(str(len(chapters))))
            files = []
            for i, (start, end, ch_title) in enumerate(chapters, 1):
                update(job, message=M("making_part", i=i, n=len(chapters)), progress=62 + 36 * (i - 1) / len(chapters))
                title = display_title(ch_title, o)
                dest = base / rel_folder / f"{i:0{width}d} - {safe_name(title)}.mp3"
                part = tmp / f"part{i}.mp3"
                cut = [(max(a, start) - start, min(b, end) - start) for a, b in talk if b > start and a < end]
                encode_mp3(audio, part, o, start=start, length=end - start, cut=cut, duration=end - start)
                tag_mp3(part, title, artist, display_title(info.get("title") or file_title, o), i, len(chapters), cover)
                shutil.move(str(part), dest)
                files.append(dest.relative_to(base).as_posix())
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
        rel = final.relative_to(base).as_posix()
        add_history(folder, vid, file_title, [rel], job.track_no)
        update(job, status="done", progress=100, file=rel,
               message=M("done_file", file=rel, s=round(sum(b - a for a, b in talk))))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def worker() -> None:
    while True:
        jid = QUEUE.get()
        job = JOBS.get(jid)
        if not job or job.status != "queued":
            continue
        with GATE:
            with LOCK:   # a song that was stopped and tried again is in the queue twice: make it once
                if job.status != "queued":
                    continue
                job.status = "looking"
            try:
                if job.kind == "resolve":
                    resolve(job)
                elif job.kind == "track":
                    download_track(job)
                if job.instead_of and job.file:   # so the collection shows that you have it
                    add_history(job.folder, history_id(job.opts, job.instead_of), job.title, [Path(job.file).as_posix()], 0)
            except Exception as e:  # noqa: BLE001
                problem = friendly_error(e)
                if job.fallback and problem["k"] in ("err_unavailable", "err_private", "err_age", "err_bot"):
                    # YouTube no longer gives a collection's video: search for the same song instead.
                    update(job, kind="resolve", url="ytsearch5:" + job.fallback, fallback="", status="queued", message="",
                           instead_of=job.video_id)
                    QUEUE.put(job.id)
                    continue
                if not isinstance(e, yt_dlp.utils.DownloadError):
                    traceback.print_exc()
                update(job, status="error", message=problem)


# --------------------------------------------------------------------------
# USB sticks
# --------------------------------------------------------------------------
COPY = {"running": False, "done": 0, "total": 0, "copied": 0, "skipped": 0, "current": "", "error": None, "drive": "",
        "finished": False, "what": "all"}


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


def copy_files(items: list[tuple[Path, str]], root: str) -> None:
    """Copy songs to the stick, in this order: [(song, path on the stick)].
    Many car radios play songs in the order they were copied."""
    COPY.update(total=len(items))
    for f, rel in items:
        dest = Path(root) / rel
        COPY["current"] = rel
        if dest.exists() and dest.stat().st_size == f.stat().st_size:
            COPY["skipped"] += 1
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, dest)
            COPY["copied"] += 1
        COPY["done"] += 1


def start_copy(root: str, work, what: str = "all"):
    """Run a copy in the background, unless one is already running."""
    if COPY["running"]:
        return jsonify(error=M("err_copy_busy")), 409
    if root not in {d["root"] for d in removable_drives()}:
        return jsonify(error=M("err_usb_missing")), 400
    COPY.update(running=True, finished=False, done=0, total=0, copied=0, skipped=0, current="", error=None,
                drive=root, what=what)

    def run():
        try:
            work()
        except UserError as e:
            COPY["error"] = M(e.key, **e.args_)
        except OSError as e:
            full = getattr(e, "winerror", None) == 112 or e.errno == 28
            COPY["error"] = M("usb_full") if full else M("err_other", text=str(e))
        finally:
            COPY.update(running=False, finished=True, current="")
    threading.Thread(target=run, daemon=True).start()
    return jsonify(ok=True)


def songs_in(base: Path, kinds: tuple[str, ...] = (".mp3", ".mp4")) -> list[Path]:
    """Songs and videos, folder by folder, in alphabetical order."""
    return sorted((f for f in base.rglob("*") if f.suffix.lower() in kinds and f.is_file()),
                  key=lambda p: [x.lower() for x in p.relative_to(base).parts])


def songs_for_usb(videos: bool, folders: set[str] | None = None) -> list[Path]:
    """The songs to copy: all of them, or only those in some folders ("" = the main folder)."""
    src = out_dir()
    files = songs_in(src, (".mp3", ".mp4") if videos else (".mp3",))
    if folders is None:
        return files
    wanted = {f or "." for f in folders}
    return [f for f in files if f.relative_to(src).parent.as_posix() in wanted]


def copy_to_usb(root: str, files: list[Path]) -> None:
    src = out_dir()
    fs = next((d["fs"] for d in removable_drives() if d["root"] == root), "")
    # A FAT32 stick can't hold a file of 4 GB or more: copy the rest, then say which.
    big = [f for f in files if fs.upper() == "FAT32" and f.stat().st_size >= 2 ** 32 - 1]
    copy_files([(f, str(f.relative_to(src))) for f in files if f not in big], root)
    if big:
        raise UserError("usb_big", name=big[0].name)


# --------------------------------------------------------------------------
# "Make a trip"
# --------------------------------------------------------------------------
TRIP = {"running": False, "done": 0, "total": 0, "songs": None, "error": None, "have": 0}
TRIP_LOCK = threading.Lock()
TRIP_LIST = ".tragoudakia-trip.json"  # on the stick: which files in the folder the app put there


def song_info(path: Path) -> dict:
    """Length and "what it sounds like" of a song, remembered for next time."""
    rel = path.relative_to(out_dir()).as_posix()
    size = path.stat().st_size
    with SOUNDS.lock:
        known = SOUNDS.data.get(rel)
    if not known or known.get("size") != size:
        length = MP3(path).info.length
        try:
            sound = trip.listen(FFMPEG, path, length)
        except Exception:  # noqa: BLE001  (odd file: it can still be in the trip)
            sound = None
        known = {"size": size, "dur": round(length, 1), "sound": sound}
        with SOUNDS.lock:
            SOUNDS.data[rel] = known
    folder = Path(rel).parent.as_posix()
    return {"path": rel, "name": path.stem, "folder": "" if folder == "." else folder,
            "dur": known["dur"], "sound": known["sound"], "size": size}


def make_trip(files: list[Path], seconds: float, style: str) -> None:
    try:
        found: list[dict] = []

        def one(f: Path) -> None:
            try:
                found.append(song_info(f))
            except Exception:  # noqa: BLE001  (unreadable MP3: leave it out)
                pass
            TRIP["done"] += 1

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(one, files))
        with SOUNDS.lock:
            SOUNDS.save()
        found.sort(key=lambda x: x["path"])
        chosen = trip.plan(found, seconds, style)
        TRIP["have"] = round(sum(x["dur"] for x in chosen))
        TRIP["songs"] = [{k: x[k] for k in ("path", "name", "folder", "dur", "size")} | {"energy": round(x["energy"], 2)}
                         for x in chosen]
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        TRIP["error"] = M("err_other", text=str(e))
    finally:
        TRIP["running"] = False


def copy_trip(root: str, name: str, files: list[Path]) -> None:
    """Put the trip on the stick as a numbered folder. An earlier trip with the
    same name is replaced, but only the files this app put there."""
    base = safe_name(name, 40)
    n, folder = 1, Path(root) / base
    while folder.exists() and not (folder / TRIP_LIST).is_file() and any(folder.iterdir()):
        n += 1
        folder = Path(root) / f"{base} {n}"
    marker = folder / TRIP_LIST
    try:
        old = [x for x in json.loads(marker.read_text(encoding="utf-8")) if isinstance(x, str)]
    except (OSError, ValueError):
        old = []
    old_files = [folder / x for x in old if x.lower().endswith(".mp3") and Path(x).name == x and (folder / x).is_file()]
    room = shutil.disk_usage(root).free + sum(f.stat().st_size for f in old_files)
    if sum(f.stat().st_size for f in files) + 2_000_000 > room:
        raise UserError("usb_full")
    for f in old_files:
        f.unlink()
    folder.mkdir(parents=True, exist_ok=True)
    width = max(2, len(str(len(files))))
    names = [f"{i:0{width}d} - " + re.sub(r"^\d{1,3} - ", "", f.stem) + ".mp3" for i, f in enumerate(files, 1)]
    marker.unlink(missing_ok=True)  # (Windows won't overwrite a hidden file)
    marker.write_text(json.dumps(names, ensure_ascii=False), encoding="utf-8")
    if os.name == "nt":
        ctypes.windll.kernel32.SetFileAttributesW(str(marker), 2)  # hidden
    copy_files([(f, f"{folder.name}/{x}") for f, x in zip(files, names)], root)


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
        j["video"] = is_video(j.pop("opts", None) or {})
    return jsonify(jobs=jobs, copy=COPY, output_dir=str(out_dir()), output_missing=missing_dir(), parallel=GATE.limit(),
                   playlists=playlists_list(), history=len(HISTORY.data),
                   ytdlp=YTDLP_VERSIONS.get("yt-dlp") or yt_dlp.version.__version__,
                   update_ready=UPDATE_STATUS.get("ready", ""),
                   app_version=APP_VERSION, app_update=selfupdate.STATE, window=bool(WINDOW),
                   eject=os.name == "nt" or sys.platform == "darwin")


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
    with LOCK:   # ("playlist" is only the heading above a playlist's songs)
        return any(j.status not in ("done", "skipped", "error", "cancelled", "playlist") for j in JOBS.values())


def read_opts(data: dict) -> dict:
    folder = str(data.get("folder", "")).strip()
    volume = data.get("volume", "even")
    if volume not in ("off", "even", "car", "soft"):
        volume = "even"
    if volume == "even" and data.get("car_mode"):  # older saved settings
        volume = "car"
    height = int(data["height"]) if str(data.get("height", "")).isdigit() else 1080
    return {
        "format": "mp4" if data.get("format") == "mp4" else "mp3",
        "height": height if height in VIDEO_HEIGHTS else 0,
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
        "fade": bool(data.get("fade", False)),
        "max_minutes": int(data["max_minutes"]) if str(data.get("max_minutes", "")).isdigit() else 0,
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
        o = dict(opts, folder=p["folder"], whole_playlist=True, skip_done=True,
                 format=p.get("format", "mp3"), height=p.get("height", 0))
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
    data = request.get_json(force=True) or {}
    job = JOBS.get(data.get("id"))
    with LOCK:
        if data.get("all"):   # everything that had a problem, in the order it is shown
            for j in [JOBS[x] for x in ORDER if x in JOBS and JOBS[x].status == "error"]:
                update(j, status="queued", message="", progress=0)
                QUEUE.put(j.id)
        elif job and data.get("anyway") and job.status == "skipped":   # "I have it, but get it again"
            update(job, opts=dict(job.opts, skip_done=False, max_minutes=0), status="queued", message="", progress=0)
            QUEUE.put(job.id)
        elif job and job.status in ("error", "cancelled"):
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
    show(target)
    return jsonify(ok=True)


def show(target: Path) -> None:
    """Open a folder, or a video with this computer's own player."""
    if os.name == "nt":
        os.startfile(target)  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])  # noqa: S603, S607
    else:
        subprocess.Popen(["xdg-open", str(target)])  # noqa: S603, S607


@app.post("/api/open-file")
def open_file():
    target = song_path(str((request.get_json(force=True) or {}).get("path", "")))
    if not target:
        return jsonify(error=M("err_not_found")), 404
    try:
        show(target)
    except OSError as e:
        return jsonify(error=M("err_other", text=str(e))), 500
    return jsonify(ok=True)


@app.get("/api/library")
def library():
    base = out_dir()
    folders: dict[str, list] = {}
    for f in songs_in(base):
        rel = f.relative_to(base)
        folder = rel.parent.as_posix() if str(rel.parent) != "." else ""
        folders.setdefault(folder, []).append({"name": f.stem, "path": rel.as_posix(), "size": f.stat().st_size,
                                               "video": f.suffix.lower() == ".mp4"})
    return jsonify(folders=[{"folder": k, "songs": v} for k, v in folders.items()])


@app.get("/api/file/<path:rel>")
def file(rel: str):
    return send_from_directory(out_dir(), rel)


def song_path(rel: str, kinds: tuple[str, ...] = (".mp3", ".mp4")) -> Path | None:
    """A song or video inside the output folder, or None (never outside it)."""
    base = out_dir().resolve()
    target = (base / rel).resolve()
    if target.suffix.lower() not in kinds or not target.is_relative_to(base) or not target.is_file():
        return None
    return target


@app.get("/api/cover/<path:rel>")
def cover(rel: str):
    """The picture inside an MP3 or MP4, for the song list."""
    target = song_path(rel)
    if target and target.suffix.lower() == ".mp4":
        try:
            pics = (MP4(target).tags or {}).get("covr")
        except Exception:  # noqa: BLE001
            pics = None
        if not pics:
            abort(404)
        resp = app.response_class(bytes(pics[0]), mimetype="image/jpeg")
        resp.headers["Cache-Control"] = "max-age=86400"
        return resp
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


@app.post("/api/rename")
def rename_song():
    """Give a song another name, or put it in another folder (or both)."""
    data = request.get_json(force=True) or {}
    target = song_path(str(data.get("path", "")))
    if not target:
        return jsonify(error=M("err_not_found")), 404
    base = out_dir().resolve()
    typed = str(data.get("name", "")).strip()
    name = safe_name(typed, 100) if typed else target.stem
    if "folder" in data:
        there = (base / str(data["folder"]).strip()).resolve()
        if there.is_relative_to(base) and there.is_dir():
            dest_dir = there    # a folder that exists keeps its own name, whatever is in it
        else:
            parts = [safe_name(p, 60) for p in re.split(r"[\\/]+", str(data["folder"])) if p.strip(" .")][:3]
            dest_dir = base.joinpath(*parts)
    else:
        dest_dir = target.parent
    dest = dest_dir / (name + target.suffix)
    if dest == target and dest.name == target.name:   # (Windows calls "song" and "Song" equal)
        return jsonify(ok=True, path=target.relative_to(base).as_posix())
    try:
        if dest.exists() and not os.path.samefile(dest, target):   # same file: only capitals changed
            return jsonify(error=M("err_exists")), 409
        dest_dir.mkdir(parents=True, exist_ok=True)
        target.rename(dest)
    except PermissionError:
        return jsonify(error=M("err_in_use")), 409
    except OSError as e:
        return jsonify(error=M("err_other", text=str(e))), 500
    if name != target.stem:
        # The car radio shows the title written inside the file, so change that too.
        title = re.sub(r"^\d{1,3} - ", "", name)
        try:
            if dest.suffix.lower() == ".mp4":
                film = MP4(dest)
                film["\xa9nam"] = title
                film.save()
            else:
                tags = ID3(dest)
                tags.setall("TIT2", [TIT2(encoding=1, text=title)])
                tags.update_to_v23()
                tags.save(dest, v2_version=3, v1=0)
        except Exception:  # noqa: BLE001  (a file without tags keeps working)
            pass
    old_rel, new_rel = target.relative_to(base).as_posix(), dest.resolve().relative_to(base).as_posix()
    with HISTORY.lock:
        for v in HISTORY.data.values():
            if old_rel in (v.get("files") or []):
                v["files"] = [new_rel if f == old_rel else f for f in v["files"]]
        HISTORY.save()
    try:
        if target.parent != base and not any(target.parent.iterdir()):
            target.parent.rmdir()
    except OSError:
        pass
    return jsonify(ok=True, path=new_rel)


# --------------------------------------------------------------------------
# Listen before downloading
# --------------------------------------------------------------------------
PREVIEWS: dict[str, tuple[float, str]] = {}   # video id -> (when it was looked up, where its sound is)
PREVIEW_LOCK = threading.Lock()


@app.get("/api/preview/<vid>")
def preview(vid: str):
    """Sends the page's player to YouTube's own sound file, so a song can be
    heard before it is downloaded. Nothing is saved."""
    if not re.fullmatch(r"[\w-]{11}", vid):
        abort(404)
    with PREVIEW_LOCK:   # one at a time: the player asks twice for the same song
        hit = PREVIEWS.get(vid)
        if not hit or time.time() - hit[0] > 1800:
            o = base_opts()
            o.update(noplaylist=True, socket_timeout=15, retries=1,
                     format="bestaudio[ext=m4a][protocol^=http]/bestaudio[protocol^=http]/best[protocol^=http]")
            try:
                with yt_dlp.YoutubeDL(o) as ydl:
                    info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
                url = info.get("url") or ""
            except Exception:  # noqa: BLE001
                url = ""
            if not url.startswith("https://"):
                abort(502)
            hit = (time.time(), url)
            for old in [k for k, v in PREVIEWS.items() if time.time() - v[0] > 1800]:
                PREVIEWS.pop(old)
            PREVIEWS[vid] = hit
    resp = redirect(hit[1], 302)
    resp.headers["Cache-Control"] = "no-store"
    return resp


# --------------------------------------------------------------------------
# Small things the computer does for the page: clipboard, taskbar, safe removal
# --------------------------------------------------------------------------
def clipboard_text() -> str:
    """The text that was copied last, or "" (Windows and Mac)."""
    try:
        if os.name == "nt":
            u32, k32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
            u32.OpenClipboard.argtypes = [ctypes.c_void_p]
            u32.GetClipboardData.restype = ctypes.c_void_p
            k32.GlobalLock.restype = ctypes.c_void_p
            k32.GlobalLock.argtypes = k32.GlobalUnlock.argtypes = k32.GlobalSize.argtypes = [ctypes.c_void_p]
            k32.GlobalSize.restype = ctypes.c_size_t
            if not u32.IsClipboardFormatAvailable(13) or not u32.OpenClipboard(None):   # 13 = text
                return ""
            try:
                handle = u32.GetClipboardData(13)
                ptr = k32.GlobalLock(handle) if handle else None
                if not ptr:
                    return ""
                try:
                    return ctypes.wstring_at(ptr, min(4000, k32.GlobalSize(handle) // 2)).split("\0")[0]
                finally:
                    k32.GlobalUnlock(handle)
            finally:
                u32.CloseClipboard()
        if sys.platform == "darwin":
            r = subprocess.run(["pbpaste"], capture_output=True, timeout=3)  # noqa: S607
            return r.stdout.decode("utf-8", "replace")[:4000]
    except Exception:  # noqa: BLE001
        pass
    return ""


CLIP_LINK = re.compile(r"(?:https?://)?(?:[\w-]+\.)*(?:youtube\.com|youtu\.be)/[^\s<>\"']+", re.I)


@app.get("/api/clipboard")
def clipboard():
    """A YouTube link that was just copied, if there is one. Anything else
    that was copied stays where it is: the page never sees it."""
    m = CLIP_LINK.search(clipboard_text())
    url = m.group(0) if m else ""
    vid = VIDEO_ID.search(url)
    playlist = bool(re.search(r"[?&]list=[\w-]+", url))
    if not vid and not playlist:
        url = ""
    return jsonify(url=url, id=vid.group(1) if vid else "", playlist=playlist)


class _FlashInfo(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("hwnd", ctypes.c_void_p), ("dwFlags", ctypes.c_uint),
                ("uCount", ctypes.c_uint), ("dwTimeout", ctypes.c_uint)]


def call_attention(text: str) -> int:
    """The songs are ready while the person is looking at something else:
    blink the app's button on the taskbar (Windows) or show a notice (Mac).
    Returns how many windows were told."""
    told = 0
    try:
        if os.name == "nt":
            u32 = ctypes.WinDLL("user32")
            u32.IsWindowVisible.argtypes = u32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
            u32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            mine: list[int] = []

            @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
            def each(hwnd, _):
                pid = ctypes.c_ulong()
                u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == os.getpid() and u32.IsWindowVisible(hwnd) and u32.GetWindowTextLengthW(hwnd):
                    mine.append(hwnd)
                return True
            u32.EnumWindows(each, 0)
            for hwnd in mine:
                # 3 = title and taskbar button, 12 = keep blinking until the window is opened
                # (a window that is already in front doesn't blink)
                u32.FlashWindowEx(ctypes.byref(_FlashInfo(ctypes.sizeof(_FlashInfo), hwnd, 3 | 12, 0, 0)))
                told += 1
        elif sys.platform == "darwin":
            subprocess.run(["osascript", "-e", "on run argv", "-e",  # noqa: S607
                            "display notification (item 1 of argv) with title (item 2 of argv)", "-e", "end run",
                            text, T("name")], capture_output=True, timeout=10)
            told = 1
    except Exception:  # noqa: BLE001
        pass
    return told


@app.post("/api/attention")
def attention():
    text = str((request.get_json(force=True) or {}).get("text", ""))[:200]
    if WINDOW:   # in a browser tab there is no window of our own to blink
        threading.Thread(target=call_attention, args=(text,), daemon=True).start()
    return jsonify(ok=True)


def eject_drive(root: str) -> str:
    """Make a USB stick safe to pull out. Returns "" when it worked, "busy"
    when a program still uses the stick, or "failed"."""
    if sys.platform == "darwin":
        r = subprocess.run(["diskutil", "eject", root], capture_output=True, timeout=60)  # noqa: S607
        return "" if r.returncode == 0 else "busy"
    if os.name != "nt":
        return "failed"
    # The way Windows itself describes it: lock the stick, unmount it, eject it.
    k32 = ctypes.WinDLL("kernel32")
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k32.DeviceIoControl.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                                    ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    k32.CloseHandle.argtypes = k32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
    handle = k32.CreateFileW(f"\\\\.\\{root[0]}:", 0xC0000000, 3, None, 3, 0, None)   # read + write, shared, must exist
    if not handle or handle == ctypes.c_void_p(-1).value:
        return "failed"
    got = ctypes.c_uint32()

    def io(code: int, data=None, size: int = 0) -> bool:
        return bool(k32.DeviceIoControl(handle, code, data, size, None, 0, ctypes.byref(got), None))
    try:
        k32.FlushFileBuffers(handle)
        for _ in range(8):   # Windows may still be finishing with it for a moment
            if io(0x00090018):   # FSCTL_LOCK_VOLUME: fails while a file on the stick is open
                break
            time.sleep(0.4)
        else:
            return "busy"
        io(0x00090020)                                          # FSCTL_DISMOUNT_VOLUME
        io(0x002D4804, ctypes.byref(ctypes.c_ubyte(0)), 1)      # IOCTL_STORAGE_MEDIA_REMOVAL: allow removal
        return "" if io(0x002D4808) else "failed"               # IOCTL_STORAGE_EJECT_MEDIA
    finally:
        k32.CloseHandle(handle)


@app.post("/api/eject")
def eject():
    root = str((request.get_json(force=True) or {}).get("root", ""))
    if COPY["running"]:
        return jsonify(error=M("err_copy_busy")), 409
    if root not in [d["root"] for d in removable_drives()]:
        return jsonify(error=M("err_usb_missing")), 404
    try:
        why = eject_drive(root)
    except Exception:  # noqa: BLE001
        why = "failed"
    if why:
        return jsonify(error=M("err_eject_busy" if why == "busy" else "err_eject")), 409
    return jsonify(ok=True)


@app.get("/api/drives")
def drives():
    return jsonify(drives=removable_drives())


@app.post("/api/usb-copy")
def usb_copy():
    data = request.get_json(force=True) or {}
    root, videos = str(data.get("root", "")), bool(data.get("videos"))
    if root and out_dir().resolve().is_relative_to(Path(root).resolve()):
        return jsonify(error=M("err_on_stick")), 400   # copying would only make everything double
    folders = {str(f) for f in data["folders"]} if isinstance(data.get("folders"), list) else None
    files = songs_for_usb(videos, folders)
    if not files:
        return jsonify(error=M("err_trip_empty")), 400
    return start_copy(root, lambda: copy_to_usb(root, files))


@app.post("/api/trip/plan")
def trip_plan():
    data = request.get_json(force=True) or {}
    try:
        minutes = max(5, min(24 * 60, int(data.get("minutes", 60))))
    except (TypeError, ValueError):
        return jsonify(error=M("err_number")), 400
    style = data.get("style") if data.get("style") in trip.STYLES else "wind_down"
    wanted = {f or "." for f in data.get("folders") or []}  # "" = the main folder
    base = out_dir()
    files = [f for f in base.rglob("*.mp3") if not wanted or f.relative_to(base).parent.as_posix() in wanted]
    if not files:
        return jsonify(error=M("err_trip_empty")), 400
    with TRIP_LOCK:
        if TRIP["running"]:
            return jsonify(ok=True)
        TRIP.update(running=True, done=0, total=len(files), songs=None, error=None)
    threading.Thread(target=make_trip, args=(files, minutes * 60, style), daemon=True).start()
    return jsonify(ok=True)


@app.get("/api/trip")
def trip_state():
    return jsonify(TRIP)


@app.post("/api/trip/copy")
def trip_copy():
    data = request.get_json(force=True) or {}
    files = [f for f in (song_path(str(x), (".mp3",)) for x in (data.get("paths") or [])[:2000]) if f]
    if not files:
        return jsonify(error=M("err_trip_empty")), 400
    name = maybe_greeklish(str(data.get("name") or "").strip() or T("trip"), {"greeklish": bool(data.get("greeklish"))})
    root = str(data.get("root", ""))
    return start_copy(root, lambda: copy_trip(root, name, files), "trip")


# Songs found for each collection since the app opened: {"clean", "songs"}.
FOUND_SONGS: dict[str, dict] = {}
FIND_LOCK = threading.Lock()
discover.setup(base_opts, lambda title: display_title(title, {}), greeklish, FOUND.data, FOUND.save)


def collections() -> list[dict]:
    return json.loads((STATIC_DIR / "collections.json").read_text(encoding="utf-8"))


def sources() -> dict:
    """Where discover.py looks for each collection's new songs."""
    return json.loads((STATIC_DIR / "sources.json").read_text(encoding="utf-8"))


def downloaded_ids() -> set[str]:
    with HISTORY.lock:
        return {k.rsplit("|", 1)[-1] for k in HISTORY.data}


@app.get("/api/collections")
def collections_list():
    """Ready-made lists of songs, and which of them are already downloaded."""
    have = downloaded_ids()
    packs = collections()
    for pack in packs:
        found = FOUND_SONGS.get(pack["id"], {})
        pack["live"] = not pack["songs"]   # no songs of its own: they are found when it's opened
        pack["clean"] = found.get("clean")
        pack["songs"] = [dict(x, new=True) for x in found.get("songs", [])] + pack["songs"]
        for song in pack["songs"]:
            song["have"] = song["id"] in have
    return jsonify(collections=packs)


@app.post("/api/collections/find")
def collections_find():
    """Looks for songs that aren't in the collection yet."""
    data = request.get_json(force=True) or {}
    pack = next((x for x in collections() if x["id"] == data.get("id")), None)
    if not pack:
        return jsonify(error=M("err_not_found")), 404
    pid, clean, live = pack["id"], bool(data.get("clean")), not pack["songs"]
    with FIND_LOCK:
        before = FOUND_SONGS.get(pid)
        if not before or before["clean"] != clean:
            before = {"clean": clean, "songs": []}
        listed = before["songs"] + pack["songs"]
        have = {x.split(".")[0] for x in downloaded_ids()} | {x["id"] for x in listed}
        try:
            songs = discover.find(pid, sources(), count=24 if live else 12, clean=clean, have=have,
                                  shown=[x["title"] for x in listed])
        except Exception as e:
            return jsonify(error=friendly_error(e)), 502
        if not songs and not discover.reachable():
            return jsonify(error=M("err_network")), 502
        FOUND_SONGS[pid] = {"clean": clean, "songs": songs + before["songs"]}
    return jsonify(found=len(songs))


@app.post("/api/collections/add")
def collections_add():
    data = request.get_json(force=True) or {}
    pack = next((x for x in collections() if x["id"] == data.get("id")), None)
    if not pack:
        return jsonify(error=M("err_not_found")), 404
    lang = SETTINGS.data.get("lang") if SETTINGS.data.get("lang") in ("el", "en") else "el"
    wanted = set(data.get("songs") or [])
    opts = dict(read_opts(data), split_chapters=False)   # one whole song each
    # The folder name typed in the collection window, or the collection's own name.
    folder = safe_name(maybe_greeklish(str(data.get("folder") or "").strip() or pack["folder"][lang], opts), 60)
    opts["folder"] = folder
    # What to add to a song's name when searching for it again.
    hint = {"el": ("παραμύθι", "τραγούδι"), "en": ("story for kids", "kids song")}[pack["lang"]][pack["kind"] != "story"]
    if pack.get("age", "kids") != "kids":
        hint = ""
    n = 0
    for song in FOUND_SONGS.get(pack["id"], {}).get("songs", []) + pack["songs"]:
        if song["id"] not in wanted:
            continue
        enqueue(new_job(kind="track", source=song["title"], url=f"https://www.youtube.com/watch?v={song['id']}", opts=opts,
                        title=song["title"], name=song["title"],
                        fallback=f"{song['title']} {hint}".strip(), folder=folder,
                        album=folder, video_id=song["id"], duration=song["dur"]))
        n += 1
    return jsonify(added=n)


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

    def video():
        pic, snd, out = tmp / "pic.mp4", tmp / "snd.wav", tmp / "βίντεο.mp4"
        run_ffmpeg(["-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:duration=3", "-pix_fmt", "yuv420p", str(pic)])
        run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=440:duration=3,volume=-25dB", "-ac", "2", str(snd)])
        make_mp4(pic, snd, out, read_opts({"format": "mp4"}), title="Βίντεο δοκιμής", cover=tmp / "cover.jpg", duration=3)
        m = MP4(out)
        assert m.tags["\xa9nam"] == ["Βίντεο δοκιμής"] and m.tags["covr"], dict(m.tags)
        levels = analyse(["-i", str(out)], [], False, True, 3)
        assert 2.8 < m.info.length < 3.3 and -13.5 < levels["lufs"] < -9, (m.info.length, levels)
        return f"{m.info.length:.2f} s, {levels['lufs']:.1f} LUFS"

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
    check("video", video)
    check("trip", lambda: (trip.listen(FFMPEG, tmp / "long.mp3", 12)
                           if run_ffmpeg(["-f", "lavfi", "-i", "sine=frequency=440:duration=12", str(tmp / "long.mp3")]) else None))
    check("collections", lambda: f"{sum(len(c['songs']) for c in collections())} songs")
    check("sources", lambda: f"{len([sources()[c['id']] for c in collections()])} collections")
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
