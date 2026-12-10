"""
Updates Tragoudakia itself from the GitHub releases page.

Nothing is installed, so an update simply puts the newer app where the
running one is:
  1. On start, ask GitHub for the latest release. If it is newer, the page shows
     an "Update" button.
  2. The button downloads the new version next to the running one and checks
     its size and SHA-256 (GitHub publishes both).
  3. Windows: a running program can't be overwritten, but it can be renamed. So
     Tragoudakia.exe becomes "Tragoudakia.old.exe" and the new file takes its name.
     Mac: the download is a .zip with Tragoudakia.app; the running app becomes
     "Tragoudakia.old.app" and the new one takes its place.
  4. The new version starts and this one quits. The next start deletes the old one.
If the folder can't be written to (e.g. a Mac app opened straight from
Downloads), or this isn't the packaged app, the button opens the download page.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from version import APP_VERSION, REPO

USER_AGENT = f"Tragoudakia/{APP_VERSION}"
STATE: dict = {"latest": "", "page": f"https://github.com/{REPO}/releases/latest", "status": "",
               "progress": 0, "error": None, "can_install": False}
_asset: dict = {}
MAC = sys.platform == "darwin"


def _key(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:4])


def exe_path() -> Path | None:
    return Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None


def app_path() -> Path | None:
    """What an update replaces: Tragoudakia.exe, or the Mac's Tragoudakia.app folder."""
    exe = exe_path()
    if exe and MAC:
        return next((p for p in exe.parents if p.suffix == ".app"), None)
    return exe if exe and sys.platform == "win32" else None


def _old_path(path: Path) -> Path:
    return path.with_name(path.stem + ".old" + path.suffix)


def mac_build_name() -> str:
    return "applesilicon" if platform.machine() == "arm64" else "intel"


def _asset_for_this_computer(assets: list[dict]) -> dict | None:
    if sys.platform == "win32":
        want = lambda n: n.endswith(".exe")  # noqa: E731
    elif MAC:
        want = lambda n: "mac" in n and n.endswith(".zip") and mac_build_name() in n.replace("-", "")  # noqa: E731
    else:
        return None
    return next((a for a in assets if want(a.get("name", "").lower())), None)


def _can_install() -> bool:
    path = app_path()
    # A Mac app opened from Downloads runs from a hidden read-only copy ("App Translocation").
    return bool(path and "/AppTranslocation/" not in str(path) and os.access(path.parent, os.W_OK))


def _check_once() -> bool:
    """Ask GitHub whether there is a newer version. False if GitHub couldn't be reached."""
    try:
        # TRAGOUDAKIA_RELEASES_API lets a test point the app at a pretend release.
        api = os.environ.get("TRAGOUDAKIA_RELEASES_API") or f"https://api.github.com/repos/{REPO}/releases/latest"
        req = urllib.request.Request(api, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310 (fixed https URL)
            rel = json.load(r)
    except Exception:  # noqa: BLE001  (offline, or no releases yet)
        return False
    latest = (rel.get("tag_name") or "").lstrip("vV")
    if latest and _key(latest) > _key(APP_VERSION) and STATE["status"] in ("", "available"):
        asset = _asset_for_this_computer(rel.get("assets") or [])
        _asset.clear()
        _asset.update(asset or {})
        STATE.update(latest=latest, page=rel.get("html_url") or STATE["page"], status="available",
                     can_install=bool(asset) and _can_install())
    return True


def check() -> None:
    """Look for a newer version now, and again every 12 hours while the app is
    open (every 5 minutes while offline)."""
    def run():
        while True:
            time.sleep(12 * 3600 if _check_once() else 300)
    threading.Thread(target=run, daemon=True).start()


def cleanup_old() -> None:
    """Delete the previous version left behind by an update."""
    path = app_path()
    if not path:
        return

    def run():
        old = _old_path(path)
        for _ in range(20):  # it may still be closing for a moment
            if not old.exists():
                return
            try:
                shutil.rmtree(old) if old.is_dir() else old.unlink()
                return
            except OSError:
                time.sleep(1)
    threading.Thread(target=run, daemon=True).start()


def _download(dest: Path) -> None:
    req = urllib.request.Request(_asset["browser_download_url"], headers={"User-Agent": USER_AGENT})
    size = int(_asset.get("size") or 0)
    h = hashlib.sha256()
    done = 0
    with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:  # noqa: S310
        while chunk := r.read(1 << 20):
            f.write(chunk)
            h.update(chunk)
            done += len(chunk)
            if size:
                STATE["progress"] = round(done * 100 / size)
    digest = (_asset.get("digest") or "").removeprefix("sha256:")
    if (size and done != size) or (digest and digest.lower() != h.hexdigest()):
        raise RuntimeError("the downloaded file is damaged")


def _swap(path: Path, new: Path) -> None:
    """Put `new` where `path` is; the running version becomes the .old one."""
    old = _old_path(path)
    if old.is_dir():
        shutil.rmtree(old)
    else:
        old.unlink(missing_ok=True)
    os.replace(path, old)          # a running program can be renamed...
    try:
        os.replace(new, path)      # ...so the new one can take its place
    except OSError:
        os.replace(old, path)
        raise


def install(quit_app) -> bool:
    """Download and switch to the new version, then call quit_app()."""
    if STATE["status"] != "available" or not STATE["can_install"] or not _asset:
        return False
    STATE.update(status="downloading", progress=0, error=None)

    def run():
        path = app_path()
        download = path.with_name(".Tragoudakia.download")
        unpacked = path.with_name(".Tragoudakia.update")
        try:
            _download(download)
            if MAC:
                shutil.rmtree(unpacked, ignore_errors=True)
                # ditto keeps the app's links and permissions, which Python's zipfile doesn't.
                subprocess.run(["ditto", "-x", "-k", str(download), str(unpacked)],  # noqa: S603, S607
                               check=True, capture_output=True)
                new_app = next(unpacked.glob("*.app"), None)
                if not new_app:
                    raise RuntimeError("the download has no app in it")
                _swap(path, new_app)
                STATE["status"] = "restarting"
                subprocess.Popen(["open", "-n", str(path), "--args", "--after-update"])  # noqa: S603, S607
            else:
                _swap(path, download)
                STATE["status"] = "restarting"
                flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                # Start the new version as a fresh program: without this it would reuse
                # this one's unpacked files, which are deleted as this one quits.
                env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI") and k != "_MEIPASS2"}
                env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
                subprocess.Popen([str(path), "--after-update"], close_fds=True, creationflags=flags,  # noqa: S603
                                 cwd=str(path.parent), env=env)
            time.sleep(0.5)
            quit_app()
        except Exception as e:  # noqa: BLE001
            STATE.update(status="available", error=str(e))
        finally:
            download.unlink(missing_ok=True)
            shutil.rmtree(unpacked, ignore_errors=True)
    threading.Thread(target=run, daemon=True).start()
    return True
