# PyInstaller recipe for Tragoudakia.
#   Windows: dist/Tragoudakia.exe  - one file, no console window.
#   Mac:     dist/Tragoudakia.app  - a normal Mac app.
# Build:  pip install -r requirements-build.txt  then  pyinstaller Tragoudakia.spec
# (GitHub does this for every release: .github/workflows/release.yml)
import shutil
import sys

from PyInstaller.utils.hooks import collect_all, collect_data_files, copy_metadata

sys.path.insert(0, SPECPATH)  # noqa: F821 (set by PyInstaller)
from version import APP_VERSION  # noqa: E402

MAC = sys.platform == "darwin"

deno = shutil.which("deno")
if not deno:
    raise SystemExit("deno not found: run  pip install deno  in the build environment")

datas = [("static", "static"), ("icon.ico", ".")]
binaries, hiddenimports = [], ["yt_dlp_ejs"]
ffmpeg = collect_data_files("imageio_ffmpeg", include_py_files=False, subdir="binaries")
if MAC:
    # On a Mac, programs must sit with the app's other code so they get signed with it.
    binaries += [(deno, "bin")] + ffmpeg
else:
    datas += [(deno, "bin")] + ffmpeg
datas += collect_data_files("yt_dlp_ejs")
datas += copy_metadata("yt-dlp") + copy_metadata("yt-dlp-ejs")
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

if not MAC:
    exe = EXE(
        pyz, a.scripts, a.binaries, a.datas, [],
        name="Tragoudakia",
        icon="icon.ico",
        console=False,
        upx=False,
        version=None,
    )
else:
    exe = EXE(
        pyz, a.scripts, [],
        exclude_binaries=True,
        name="Tragoudakia",
        console=False,
        upx=False,
        argv_emulation=False,
    )
    coll = COLLECT(exe, a.binaries, a.datas, name="Tragoudakia", upx=False)
    app = BUNDLE(
        coll,
        name="Tragoudakia.app",
        icon="icon.icns",
        bundle_identifier="com.teraburn.tragoudakia",
        version=APP_VERSION,
        info_plist={
            "CFBundleName": "Tragoudakia",
            "CFBundleDisplayName": "Tragoudakia",
            "CFBundleShortVersionString": APP_VERSION,
            "CFBundleVersion": APP_VERSION,
            "LSApplicationCategoryType": "public.app-category.music",
            "LSMinimumSystemVersion": "12.0",
            "NSHighResolutionCapable": True,
            "NSHumanReadableCopyright": "Tragoudakia - github.com/TeraBurn/tragoudakia",
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
            # Shown by macOS the first time the app needs these places.
            "NSRemovableVolumesUsageDescription": "Tragoudakia copies your songs to the USB stick.",
            "NSDesktopFolderUsageDescription": "Tragoudakia saves songs in the folder you choose.",
            "NSDocumentsFolderUsageDescription": "Tragoudakia saves songs in the folder you choose.",
            "NSDownloadsFolderUsageDescription": "Tragoudakia saves songs in the folder you choose.",
        },
    )
