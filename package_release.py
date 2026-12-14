"""Package only tested builds and public assets, never runtime configuration."""
import os
from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

from app_version import NAME, VERSION

DIST = Path("dist")
PUBLISH = Path("publish")
DOCS = ("README.md", "LICENSE", "screenshot.png")


def docs(folder, unix=False):
    for name in DOCS:
        shutil.copy2(name, folder / name)
    if unix:
        shutil.copytree("licenses", folder / "licenses")


def main():
    target = os.environ["TARGET"]
    arch = platform.machine().lower().replace("amd64", "x86_64")
    system = "macOS" if sys.platform == "darwin" else platform.system()
    if target != f"{system}-{arch}":
        raise SystemExit(f"Expected {target}, found {system}-{arch}")
    PUBLISH.mkdir(exist_ok=False)
    if system == "Windows":
        exe = DIST / f"{NAME}.exe"
        version = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", f"(Get-Item '{exe}').VersionInfo.ProductVersion"],
            text=True).strip()
        if version != VERSION:
            raise SystemExit("Bad executable version")
        shutil.copy2(exe, PUBLISH)
        archive = PUBLISH / f"{NAME}.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
            for path in (exe, *map(Path, DOCS), Path("assets/logo_neu.png"), Path("assets/logo_sapi.png")):
                rel = path.name if path == exe else path.as_posix()
                output.write(path, f"{NAME}/{rel}")
        with zipfile.ZipFile(archive) as output:
            assert output.testzip() is None
        return

    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    with tempfile.TemporaryDirectory() as stage:
        stage = Path(stage)
        if system == "macOS":
            bundle = DIST / f"{NAME}.app"
            with (bundle / "Contents/Info.plist").open("rb") as file:
                assert plistlib.load(file)["CFBundleShortVersionString"] == VERSION
            if subprocess.run(["codesign", "--verify", "--deep", str(bundle)]).returncode:
                subprocess.run(["codesign", "-s", "-", "--force", "--deep", "--timestamp=none",
                                str(bundle)], check=True)
                subprocess.run(["codesign", "--verify", "--deep", str(bundle)], check=True)
            docs(stage, unix=True)
            subprocess.run(["ditto", str(bundle), str(stage / bundle.name)], check=True)
            archive = PUBLISH / f"{NAME}-{target}.zip"
            subprocess.run(["ditto", "-c", "-k", "--sequesterRsrc", str(stage), str(archive)], check=True)
            restored = stage / "test"
            subprocess.run(["ditto", "-x", "-k", str(archive), str(restored)], check=True)
            exe = restored / bundle.name / "Contents/MacOS" / NAME
        else:
            docs(DIST / NAME, unix=True)
            archive = PUBLISH / f"{NAME}-{target}.tar.gz"
            with tarfile.open(archive, "w:gz", compresslevel=6) as tar:
                tar.add(DIST / NAME, arcname=NAME)
            with tarfile.open(archive) as tar:
                tar.extractall(stage, filter="data")
            exe = stage / NAME / NAME
            assert subprocess.check_output([str(exe), "--version"], text=True).strip() == VERSION
        subprocess.run([str(exe), "--self-test"], env=env, cwd=stage, timeout=60, check=True)
        print(f"Verified {target} {VERSION} from {archive}")


if __name__ == "__main__":
    main()
