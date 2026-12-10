"""
Keeps YouTube support working in the packaged Tragoudakia.exe.

YouTube changes often, and yt-dlp releases a fix within days. The .exe can't
run pip, so it downloads the newest yt-dlp wheels from PyPI into its data
folder, checks their SHA-256 against PyPI, and uses them from the next start.
Wheels are zip files, and Python imports pure-Python packages straight from a
zip, so nothing is unpacked or installed.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import urllib.request
from importlib import metadata
from pathlib import Path

PACKAGES = ("yt-dlp", "yt-dlp-ejs")
USER_AGENT = "Tragoudakia-updater"


def _key(version: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", version))


def _bundled(name: str) -> str:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return "0"


def _wheels(folder: Path, name: str) -> list[tuple[tuple, Path]]:
    prefix = name.replace("-", "_") + "-"
    found = []
    for p in folder.glob(prefix + "*.whl"):
        version = p.name[len(prefix):].split("-")[0]
        found.append((_key(version), p))
    return sorted(found)


def activate(folder: Path) -> dict[str, str]:
    """Put downloaded wheels that are newer than the bundled ones first on
    sys.path. Call before importing yt_dlp. Returns the versions in use."""
    used = {}
    for name in PACKAGES:
        bundled = _bundled(name)
        newest = _wheels(folder, name)[-1:] if folder.is_dir() else []
        if newest and newest[0][0] > _key(bundled):
            sys.path.insert(0, str(newest[0][1]))
            used[name] = ".".join(map(str, newest[0][0]))
        else:
            used[name] = bundled
    return used


def _fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310 (fixed https URL)
        return json.load(r)


def _update_one(folder: Path, name: str, in_use: str) -> str | None:
    info = _fetch_json(f"https://pypi.org/pypi/{name}/json")
    latest = info["info"]["version"]
    if _key(latest) <= _key(in_use):
        return None
    if any(k == _key(latest) for k, _ in _wheels(folder, name)):
        return latest  # already downloaded, used from the next start
    wheel = next((f for f in info["urls"] if f["packagetype"] == "bdist_wheel"
                  and f["filename"].endswith("-py3-none-any.whl")), None)
    if not wheel or not wheel["url"].startswith("https://files.pythonhosted.org/"):
        return None
    req = urllib.request.Request(wheel["url"], headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as r:  # noqa: S310
        data = r.read()
    if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / (wheel["filename"] + ".part")
    tmp.write_bytes(data)
    tmp.replace(folder / wheel["filename"])
    for _, old in _wheels(folder, name)[:-2]:  # keep the newest two
        old.unlink(missing_ok=True)
    return latest


def check_in_background(folder: Path, in_use: dict[str, str], status: dict) -> None:
    def run():
        got = {}
        for name in PACKAGES:
            try:
                v = _update_one(folder, name, in_use.get(name, "0"))
                if v:
                    got[name] = v
            except Exception:  # noqa: BLE001  (offline, PyPI down: try next time)
                pass
        if got:
            status["ready"] = got.get("yt-dlp") or next(iter(got.values()))
    threading.Thread(target=run, daemon=True).start()
