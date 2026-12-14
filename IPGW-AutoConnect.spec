# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import sys
from PyInstaller.utils.hooks import collect_all

root = Path(SPECPATH)
info = {}
exec((root / "app_version.py").read_text(encoding="utf-8"), info)
name, version = info["NAME"], info["VERSION"]
windows = sys.platform == "win32"
excluded = ["numpy", "matplotlib", "IPython", "pytest"]
if windows:
    datas, binaries, hidden = collect_all("customtkinter")
    excluded += ["PySide6", "qt_app", "unix_guard", "unix_proxy"]
else:
    datas = [(str(root / "assets" / filename), "assets") for filename in ("logo_neu.png", "logo_sapi.png")]
    binaries, hidden = [], []
    excluded += ["tkinter", "windows_app", "pystray", "winproxy", "family_filter", "net_guard"]

a = Analysis(["app.py"], pathex=[], binaries=binaries, datas=datas,
             hiddenimports=hidden, excludes=excluded, noarchive=False)
pyz = PYZ(a.pure)
if windows:
    resource = Path(workpath) / "version.txt"
    template = (root / "version_info.txt").read_text(encoding="utf-8")
    parts = tuple(map(int, version.split("."))) + (0,)
    resource.write_text(template.replace("@VERSION@", version)
                        .replace("@FILE_VERSION@", str(parts)), encoding="utf-8")
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name=name, upx=False, console=False,
              icon="app.ico", version=str(resource))
else:
    exe = EXE(pyz, a.scripts, [], name=name, exclude_binaries=True,
              upx=False, console=False)
    collection = COLLECT(exe, a.binaries, a.datas, name=name, upx=False)
    if sys.platform == "darwin":
        app = BUNDLE(collection, name=name + ".app", icon="assets/logo_neu.png",
                     bundle_identifier="org.ipgw.autoconnect", version=version,
                     info_plist={"CFBundleShortVersionString": version,
                                 "NSHighResolutionCapable": True})
