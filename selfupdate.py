"""
Updates Tragoudakia itself from the GitHub releases page.

The app is a single file with nothing installed, so an update is simply a
newer Tragoudakia.exe in the same place:
  1. On start, ask GitHub for the latest release. If it is newer, the page shows
     an "Update" button.
  2. The button downloads the new file next to the running one and checks its
     size and SHA-256 (GitHub publishes both).
  3. Windows can't overwrite a running program, but it can rename it. So the
     running file becomes "Tragoudakia.old.exe", the new file takes its name,
     the new one starts, and this one quits. The next start deletes the old file.
If the folder can't be written to, or this isn't the packaged Windows app, the
button opens the download page instead.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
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


def _key(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:4])


def exe_path() -> Path | None:
    return Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None


def _old_path(exe: Path) -> Path:
    return exe.with_name(exe.stem + ".old" + exe.suffix)


def _asset_for_this_computer(assets: list[dict]) -> dict | None:
    if sys.platform == "win32":
        want = lambda n: n.lower().endswith(".exe")  # noqa: E731
    elif sys.platform == "darwin":
        want = lambda n: "mac" in n.lower() and n.lower().endswith((".zip", ".dmg"))  # noqa: E731
    else:
        return None
    return next((a for a in assets if want(a.get("name", ""))), None)


def _can_install() -> bool:
    exe = exe_path()
    return bool(exe and sys.platform == "win32" and os.access(exe.parent, os.W_OK))


def check() -> None:
    """Ask GitHub once whether there is a newer version (in the background)."""
    def run():
        try:
            # TRAGOUDAKIA_RELEASES_API lets a test point the app at a pretend release.
            api = os.environ.get("TRAGOUDAKIA_RELEASES_API") or f"https://api.github.com/repos/{REPO}/releases/latest"
            req = urllib.request.Request(api,
                                         headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310 (fixed https URL)
                rel = json.load(r)
        except Exception:  # noqa: BLE001  (offline, or no releases yet)
            return
        latest = (rel.get("tag_name") or "").lstrip("vV")
        if not latest or _key(latest) <= _key(APP_VERSION):
            return
        asset = _asset_for_this_computer(rel.get("assets") or [])
        _asset.clear()
        _asset.update(asset or {})
        STATE.update(latest=latest, page=rel.get("html_url") or STATE["page"], status="available",
                     can_install=bool(asset) and _can_install())
    threading.Thread(target=run, daemon=True).start()


def cleanup_old() -> None:
    """Delete the previous version left behind by an update."""
    exe = exe_path()
    if not exe:
        return

    def run():
        old = _old_path(exe)
        for _ in range(20):  # it may still be closing for a moment
            if not old.exists():
                return
            try:
                old.unlink()
                return
            except OSError:
                time.sleep(1)
    threading.Thread(target=run, daemon=True).start()


def install(quit_app) -> bool:
    """Download and switch to the new version, then call quit_app()."""
    if STATE["status"] != "available" or not STATE["can_install"] or not _asset:
        return False
    STATE.update(status="downloading", progress=0, error=None)

    def run():
        exe = exe_path()
        new = exe.with_name(exe.stem + ".download")
        try:
            req = urllib.request.Request(_asset["browser_download_url"], headers={"User-Agent": USER_AGENT})
            size = int(_asset.get("size") or 0)
            h = hashlib.sha256()
            done = 0
            with urllib.request.urlopen(req, timeout=60) as r, open(new, "wb") as f:  # noqa: S310
                while chunk := r.read(1 << 20):
                    f.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    if size:
                        STATE["progress"] = round(done * 100 / size)
            digest = (_asset.get("digest") or "").removeprefix("sha256:")
            if (size and done != size) or (digest and digest.lower() != h.hexdigest()):
                raise RuntimeError("the downloaded file is damaged")
            old = _old_path(exe)
            old.unlink(missing_ok=True)
            os.replace(exe, old)          # a running program can be renamed...
            try:
                os.replace(new, exe)      # ...so the new one can take its place
            except OSError:
                os.replace(old, exe)
                raise
            STATE["status"] = "restarting"
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            # Start the new version as a fresh program: without this it would reuse
            # this one's unpacked files, which are deleted as this one quits.
            env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI") and k != "_MEIPASS2"}
            env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
            subprocess.Popen([str(exe), "--after-update"], close_fds=True, creationflags=flags,  # noqa: S603
                             cwd=str(exe.parent), env=env)
            time.sleep(0.5)
            quit_app()
        except Exception as e:  # noqa: BLE001
            new.unlink(missing_ok=True)
            STATE.update(status="available", error=str(e))
    threading.Thread(target=run, daemon=True).start()
    return True
