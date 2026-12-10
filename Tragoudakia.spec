# PyInstaller recipe for Tragoudakia.exe: one file, no console window.
# Build:  .venv\Scripts\pyinstaller Tragoudakia.spec   (see README, "Build the .exe")
import shutil
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, copy_metadata

deno = shutil.which("deno")
if not deno:
    raise SystemExit("deno.exe not found: run  pip install deno  in the build venv")

datas = [("static", "static"), ("icon.ico", "."), (deno, "bin")]
datas += collect_data_files("imageio_ffmpeg", include_py_files=False, subdir="binaries")
datas += collect_data_files("yt_dlp_ejs")
datas += copy_metadata("yt-dlp") + copy_metadata("yt-dlp-ejs")
binaries, hiddenimports = [], ["yt_dlp_ejs"]
for pkg in ("webview",):
    d, b, h = collect_all(pkg)
    datas, binaries, hiddenimports = datas + d, binaries + b, hiddenimports + h

a = Analysis(
    ["app.py"],
    datas=datas,
    binaries=binaries,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "matplotlib", "numpy", "PIL", "pytest"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, a.binaries, a.datas, [],
    name="Tragoudakia",
    icon="icon.ico",
    console=False,
    upx=False,
    version=None,
)
