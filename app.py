"""
Tragoudakia (Τραγουδάκια) - YouTube songs to MP3 for the car.

A small web app that runs only on this computer. Paste YouTube links
(videos or playlists) or just type a song name, and it saves MP3 files
that car radios can play, then copies them to a USB stick.
"""
from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import shutil
import socket
import string
import sys
import threading
import time
import traceback
import unicodedata
import uuid
import webbrowser
from dataclasses import asdict, dataclass, field
from pathlib import Path

import imageio_ffmpeg
import yt_dlp
from flask import Flask, abort, jsonify, request, send_from_directory
from mutagen.id3 import ID3, TALB, TIT2, TPE1, TPE2, TRCK, ID3NoHeaderError

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
SETTINGS_FILE = APP_DIR / "settings.json"
WORK_DIR = APP_DIR / ".work"
DEFAULT_OUT = APP_DIR / "MP3s"
HOST = "127.0.0.1"
PORT = 8765
WORKERS = 2

# The "deno" JavaScript runtime (installed into the virtualenv) is needed by
# yt-dlp to read YouTube pages. Put the venv's Scripts folder on PATH.
os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
def load_settings() -> dict:
    s = {"output_dir": str(DEFAULT_OUT)}
    try:
        s.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return s


SETTINGS = load_settings()


def save_settings() -> None:
    SETTINGS_FILE.write_text(json.dumps(SETTINGS, indent=2, ensure_ascii=False), encoding="utf-8")


def out_dir() -> Path:
    p = Path(SETTINGS["output_dir"])
    p.mkdir(parents=True, exist_ok=True)
    return p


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
    message: str = ""
    folder: str = ""          # sub-folder inside the output folder
    filename: str = ""
    file: str = ""            # final path relative to output folder
    album: str = ""
    track_no: int = 0
    track_total: int = 0
    duration: float = 0.0     # seconds, if known
    parent: str = ""
    created: float = field(default_factory=time.time)


JOBS: dict[str, Job] = {}
ORDER: list[str] = []
LOCK = threading.RLock()
QUEUE: "queue.Queue[str]" = queue.Queue()


def new_job(**kw) -> Job:
    job = Job(id=uuid.uuid4().hex[:12], **kw)
    with LOCK:
        JOBS[job.id] = job
    return job


def update(job: Job, **kw) -> None:
    with LOCK:
        for k, v in kw.items():
            setattr(job, k, v)


def friendly_error(err: object) -> str:
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(err)).replace("ERROR: ", "").strip()
    low = msg.lower()
    if "confirm your age" in low or "age-restricted" in low or "inappropriate for some users" in low:
        return "Age-restricted video – YouTube won't allow it without signing in."
    if "private video" in low:
        return "This video is private."
    if "not a bot" in low:
        return "YouTube asked for a bot check. Wait a bit and try again (restarting the app also updates the downloader)."
    if "video unavailable" in low or "not available" in low:
        return "Video unavailable (removed, or blocked in your country)."
    if "getaddrinfo" in low or "unable to download webpage" in low or "timed out" in low:
        return "Network problem – check your internet connection."
    msg = re.sub(r"^\[[^\]]+\]\s*[\w-]+:\s*", "", msg)
    return msg[:300]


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


def display_title(raw: str, opts: dict) -> str:
    t = clean_title(raw) if opts.get("clean_titles", True) else unicodedata.normalize("NFC", raw or "track")
    # Emoji and symbols show up as boxes on car radios.
    t = "".join(c for c in t if unicodedata.category(c) not in ("So", "Sk", "Cs", "Co", "Cn", "Cf"))
    t = re.sub(r"\s{2,}", " ", t).strip() or "track"
    if opts.get("greeklish"):
        t = greeklish(t)
    return t


def make_track(job: Job, url: str, raw_title: str, folder: str, album: str, no: int = 0, total: int = 0,
               duration: float | None = 0) -> None:
    title = display_title(raw_title, job.opts)
    width = max(2, len(str(total)))
    fname = safe_name(title)
    if no:
        fname = f"{no:0{width}d} - {fname}"
    update(job, kind="track", url=url, title=title, folder=folder, album=album,
           filename=fname + ".mp3", track_no=no, track_total=total, status="queued", message="",
           duration=float(duration or 0))


def resolve(job: Job) -> None:
    """Look up what the user pasted: one video, a playlist, or a search."""
    update(job, status="looking", message="Looking it up…")
    o = base_opts()
    o.update(extract_flat="in_playlist", noplaylist=not job.opts.get("whole_playlist"))
    with yt_dlp.YoutubeDL(o) as ydl:
        info = ydl.extract_info(job.url, download=False)

    user_folder = job.opts.get("folder", "")
    if info.get("_type") in ("playlist", "multi_video"):
        entries = [e for e in (info.get("entries") or []) if e]
        videos = [e for e in entries
                  if e.get("ie_key") not in ("YoutubeTab",)
                  and (e.get("title") or "") not in ("[Private video]", "[Deleted video]")]
        if job.url.startswith("ytsearch"):
            if not videos:
                raise RuntimeError("Nothing found for that search.")
            e = videos[0]
            make_track(job, e.get("url") or f"https://www.youtube.com/watch?v={e['id']}",
                       e.get("title") or e.get("id"), user_folder, user_folder or "YouTube",
                       duration=e.get("duration"))
            download_track(job)
            return
        if not videos:
            if any(e.get("ie_key") == "YoutubeTab" for e in entries):
                raise RuntimeError("This looks like a channel. Open its 'Videos' tab or a playlist and paste that link.")
            raise RuntimeError("This playlist is empty (or all its videos are private).")

        pl_title = info.get("title") or "Playlist"
        if job.opts.get("greeklish"):
            pl_title = greeklish(pl_title)
        folder = user_folder or safe_name(pl_title, 60)
        total = len(videos)
        update(job, kind="playlist", status="playlist", title=pl_title, folder=folder,
               message=f"{total} songs", track_total=total)
        children = []
        for n, e in enumerate(videos, 1):
            child = new_job(kind="track", source=job.source, opts=job.opts, parent=job.id,
                            url=e.get("url") or f"https://www.youtube.com/watch?v={e['id']}")
            make_track(child, child.url, e.get("title") or e.get("id"), folder, pl_title, n, total,
                       duration=e.get("duration"))
            children.append(child.id)
        with LOCK:
            idx = ORDER.index(job.id) + 1 if job.id in ORDER else len(ORDER)
            ORDER[idx:idx] = children
        for cid in children:
            QUEUE.put(cid)
        return

    # A single video
    make_track(job, info.get("webpage_url") or job.url, info.get("title") or info.get("id"),
               user_folder, user_folder or "YouTube", duration=info.get("duration"))
    download_track(job, info)


def tag_mp3(path: Path, title: str, artist: str, album: str, no: int, total: int) -> None:
    """Write tags as ID3v2.3 + UTF-16: the combination car radios display best,
    including Greek and other non-English letters."""
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()
    # Drop leftover text tags from YouTube so the radio shows ours.
    for key in list(tags.keys()):
        if key.startswith(("T", "COMM", "TXXX")):
            del tags[key]
    tags.add(TIT2(encoding=1, text=title))
    if artist:
        tags.add(TPE1(encoding=1, text=artist))
        tags.add(TPE2(encoding=1, text=artist))
    if album:
        tags.add(TALB(encoding=1, text=album))
    if no:
        tags.add(TRCK(encoding=1, text=f"{no}/{total}"))
    tags.update_to_v23()
    tags.save(path, v2_version=3, v1=0)  # v1=0: no old Latin-only ID3v1 tag (it can't hold Greek)


# Anything quieter than this counts as silence. -50 dB is very quiet, so soft
# intros / fade-outs of the actual music are kept.
SILENCE_DB = "-50dB"
TRIM_END_MAX_SECONDS = 20 * 60


def silence_filters(duration: float) -> list[str]:
    """ffmpeg filters that cut silence at the start and end of a song.
    Keeps a tiny bit (0.2 s / 0.5 s) so songs don't start or stop abruptly."""
    start = f"silenceremove=start_periods=1:start_duration=0.1:start_threshold={SILENCE_DB}:start_silence=0.2"
    filters = [start]
    # Trimming the end means reversing the whole song in memory, so skip it
    # for very long videos (or when the length is unknown).
    if 0 < duration <= TRIM_END_MAX_SECONDS:
        end = f"silenceremove=start_periods=1:start_duration=0.1:start_threshold={SILENCE_DB}:start_silence=0.5"
        filters += ["areverse", end, "areverse"]
    return filters


def download_track(job: Job, known_info: dict | None = None) -> None:
    final = out_dir() / job.folder / job.filename
    if final.exists():
        update(job, status="skipped", progress=100, message="Already downloaded",
               file=str(final.relative_to(out_dir())))
        return

    tmp = WORK_DIR / job.id
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    update(job, status="downloading", progress=1, message="")

    def on_progress(d: dict) -> None:
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total:
                update(job, progress=max(job.progress, min(85.0, d.get("downloaded_bytes", 0) / total * 85)))
        elif d.get("status") == "finished":
            update(job, progress=86)

    def on_pp(d: dict) -> None:
        if d.get("status") == "started" and d.get("postprocessor") == "ExtractAudio":
            update(job, status="converting", progress=90)

    o = base_opts()
    quality = str(job.opts.get("quality", "192"))
    if quality not in ("128", "192", "256", "320"):
        quality = "192"
    pps = []
    if job.opts.get("cover", True):
        pps.append({"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"})
    pps.append({"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": quality})
    if job.opts.get("cover", True):
        pps.append({"key": "EmbedThumbnail"})
    filters = []
    if job.opts.get("trim_silence"):
        filters += silence_filters(job.duration)
    if job.opts.get("normalize"):
        filters.append("loudnorm=I=-14:TP=-1.5:LRA=11")
    ea_args = (["-af", ",".join(filters)] if filters else []) + ["-ar", "44100"]
    o.update({
        "format": "bestaudio/best",
        "outtmpl": str(tmp / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "writethumbnail": bool(job.opts.get("cover", True)),
        "postprocessors": pps,
        "postprocessor_args": {"extractaudio": ea_args},
        "progress_hooks": [on_progress],
        "postprocessor_hooks": [on_pp],
    })
    try:
        with yt_dlp.YoutubeDL(o) as ydl:
            info = ydl.extract_info(job.url, download=True)
        mp3 = next(tmp.glob("*.mp3"), None)
        if not mp3:
            raise RuntimeError("Conversion to MP3 failed.")
        artists = info.get("artists") or []
        artist = strip_topic(artists[0] if artists else (info.get("creator") or info.get("uploader") or info.get("channel")))
        if job.opts.get("greeklish"):
            artist = greeklish(artist)
        tag_mp3(mp3, job.title, artist, job.album, job.track_no, job.track_total)
        final.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(mp3), final)
        update(job, status="done", progress=100, file=str(final.relative_to(out_dir())), message="")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def worker() -> None:
    while True:
        jid = QUEUE.get()
        job = JOBS.get(jid)
        if not job or job.status == "cancelled":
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
COPY = {"running": False, "done": 0, "total": 0, "copied": 0, "skipped": 0, "current": "", "error": "", "drive": "", "finished": False}


def removable_drives() -> list[dict]:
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
        COPY["error"] = "USB stick is full." if getattr(e, "winerror", None) == 112 or e.errno == 28 else str(e)
    finally:
        COPY.update(running=False, finished=True, current="")


# --------------------------------------------------------------------------
# Web server
# --------------------------------------------------------------------------
app = Flask(__name__, static_folder=None)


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


@app.get("/api/state")
def state():
    with LOCK:
        jobs = [asdict(JOBS[j]) for j in ORDER if j in JOBS]
    for j in jobs:
        j.pop("opts", None)
    return jsonify(jobs=jobs, copy=COPY, output_dir=str(out_dir()))


@app.post("/api/add")
def add():
    data = request.get_json(force=True) or {}
    lines = [l.strip() for l in str(data.get("text", "")).splitlines() if l.strip()]
    opts = {
        "quality": str(data.get("quality", "192")),
        "cover": bool(data.get("cover", True)),
        "normalize": bool(data.get("normalize", False)),
        "clean_titles": bool(data.get("clean_titles", True)),
        "whole_playlist": bool(data.get("whole_playlist", False)),
        "greeklish": bool(data.get("greeklish", False)),
        "trim_silence": bool(data.get("trim_silence", True)),
        "folder": safe_name(str(data.get("folder", "")).strip(), 60) if str(data.get("folder", "")).strip() else "",
    }
    added = 0
    for line in lines[:500]:
        if re.match(r"^(https?://)?([\w-]+\.)*(youtube\.com|youtu\.be|youtube-nocookie\.com)/", line, re.I):
            url = line if line.lower().startswith("http") else "https://" + line
        elif re.match(r"^https?://", line, re.I):
            url = line
        else:
            url = "ytsearch1:" + line  # plain words -> search YouTube, take the top result
        job = new_job(kind="resolve", source=line, url=url, opts=opts, title=line)
        with LOCK:
            ORDER.append(job.id)
        QUEUE.put(job.id)
        added += 1
    return jsonify(added=added)


@app.post("/api/retry")
def retry():
    jid = (request.get_json(force=True) or {}).get("id")
    job = JOBS.get(jid)
    if job and job.status in ("error", "cancelled"):
        update(job, status="queued", message="", progress=0,
               kind="track" if job.filename else "resolve")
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
                j.status, j.message = "cancelled", "Cancelled"
    return jsonify(ok=True)


@app.get("/api/settings")
def get_settings():
    return jsonify(output_dir=str(out_dir()))


@app.post("/api/settings")
def set_settings():
    path = str((request.get_json(force=True) or {}).get("output_dir", "")).strip()
    if not path:
        return jsonify(error="Please enter a folder."), 400
    try:
        Path(path).mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return jsonify(error=f"Can't use that folder: {e}"), 400
    SETTINGS["output_dir"] = str(Path(path).resolve())
    save_settings()
    return jsonify(output_dir=SETTINGS["output_dir"])


@app.post("/api/pick-folder")
def pick_folder():
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askdirectory(initialdir=str(out_dir()), title="Where should the MP3s be saved?")
        root.destroy()
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f"Folder picker unavailable: {e}"), 500
    if chosen:
        SETTINGS["output_dir"] = str(Path(chosen).resolve())
        save_settings()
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
    return jsonify(ok=True)


@app.get("/api/library")
def library():
    base = out_dir()
    folders: dict[str, list] = {}
    for f in sorted(base.rglob("*.mp3"), key=lambda p: [x.lower() for x in p.relative_to(base).parts]):
        rel = f.relative_to(base)
        folder = str(rel.parent) if str(rel.parent) != "." else ""
        folders.setdefault(folder, []).append({"name": f.stem, "path": rel.as_posix(), "size": f.stat().st_size})
    return jsonify(folders=[{"folder": k, "songs": v} for k, v in folders.items()])


@app.get("/api/file/<path:rel>")
def file(rel: str):
    return send_from_directory(out_dir(), rel)


@app.get("/api/drives")
def drives():
    return jsonify(drives=removable_drives())


@app.post("/api/usb-copy")
def usb_copy():
    root = str((request.get_json(force=True) or {}).get("root", ""))
    if COPY["running"]:
        return jsonify(error="Already copying."), 409
    if root not in {d["root"] for d in removable_drives()}:
        return jsonify(error="USB stick not found – is it plugged in?"), 400
    COPY.update(running=True, finished=False, done=0, total=0, copied=0, skipped=0, current="", error="", drive=root)
    threading.Thread(target=copy_to_usb, args=(root,), daemon=True).start()
    return jsonify(ok=True)


def already_running() -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, PORT)) == 0


def main() -> None:
    url = f"http://{HOST}:{PORT}/"
    if already_running():
        print(f"Already running – opening {url}")
        webbrowser.open(url)
        return
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    out_dir()
    for _ in range(WORKERS):
        threading.Thread(target=worker, daemon=True).start()
    if "--no-browser" not in sys.argv:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    print("=" * 60)
    print(f"  Tragoudakia is running at {url}")
    print(f"  Songs are saved to: {out_dir()}")
    print("  Keep this window open while you use it. Close it to stop.")
    print("=" * 60)
    from werkzeug.serving import run_simple
    run_simple(HOST, PORT, app, threaded=True)


if __name__ == "__main__":
    main()
