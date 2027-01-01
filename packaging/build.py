"""Build, self-test and package the app for the OS this runs on:
uv run --extra desktop --group bundle python packaging/build.py

On macOS, MACOS_SIGN_IDENTITY signs with that certificate, and NOTARY_KEY_FILE,
NOTARY_KEY_ID and NOTARY_ISSUER_ID then notarize. On Windows the workflow signs
between the two steps, so that the installer holds signed files."""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path
from urllib.request import urlopen

from eth_rescue.desktop.update import platform_name

HERE = Path(__file__).resolve().parent
NAME = "ETH Rescue"
INNO_SETUP = Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe")
APPIMAGE = "https://github.com/AppImage"
# Pinned release files by machine: (path, sha256).
APPIMAGE_TOOL = {
    "x86_64": "ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0",
    "aarch64": "f0837e7448a0c1e4e650a93bb3e85802546e60654ef287576f46c71c126a9158",
}
APPIMAGE_RUNTIME = {
    "x86_64": "2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d",
    "aarch64": "00cbdfcf917cc6c0ff6d3347d59e0ca1f7f45a6df1a428a0d6d8a78664d87444",
}
DESKTOP_ENTRY = f"""[Desktop Entry]
Type=Application
Name={NAME}
Exec=eth-rescue
Icon=eth-rescue
Categories=Finance;
"""
APP_RUN = f"""#!/bin/sh
exec "$APPDIR/app/{NAME}" "$@"
"""


def run(*command: str | Path, **env: str) -> None:
    subprocess.run([str(c) for c in command], check=True, env=os.environ | env)


def executable(dist: Path) -> Path:
    if sys.platform == "darwin":
        return dist / f"{NAME}.app/Contents/MacOS/{NAME}"
    return dist / NAME / (f"{NAME}.exe" if sys.platform == "win32" else NAME)


def download(url: str, sha256: str, path: Path) -> Path:
    with urlopen(url, timeout=60) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != sha256:
        raise SystemExit(f"{url} does not match its pinned checksum")
    path.write_bytes(data)
    path.chmod(0o755)
    return path


def notarize(path: Path, ticket_for: Path) -> None:
    """Apple scans `path`; the ticket lets `ticket_for` open without a connection."""
    run("xcrun", "notarytool", "submit", path, "--wait", "--timeout", "20m",
        "--key", os.environ["NOTARY_KEY_FILE"],
        "--key-id", os.environ["NOTARY_KEY_ID"],
        "--issuer", os.environ["NOTARY_ISSUER_ID"])  # fmt: skip
    # Fails if Apple rejected the upload, because then there is no ticket.
    run("xcrun", "stapler", "staple", ticket_for)


def package_macos(dist: Path, out: Path) -> None:
    identity = os.environ.get("MACOS_SIGN_IDENTITY")
    if identity:
        app = dist / f"{NAME}.app"
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "app.zip"
            run("ditto", "-c", "-k", "--keepParent", app, archive)
            notarize(archive, ticket_for=app)
    with tempfile.TemporaryDirectory() as folder:
        run("ditto", dist / f"{NAME}.app", Path(folder) / f"{NAME}.app")
        (Path(folder) / "Applications").symlink_to("/Applications")
        run("hdiutil", "create", "-quiet", "-ov", "-volname", NAME,
            "-srcfolder", folder, "-format", "UDZO", out)  # fmt: skip
    if identity:
        run("codesign", "--sign", identity, "--timestamp", out)
        notarize(out, ticket_for=out)


def package_windows(dist: Path, out: Path) -> None:
    defines = {
        "Version": version("eth-rescue"),
        "Dist": dist / NAME,
        "Out": out.parent,
        "OutName": out.stem,
    }
    flags = [f"/D{name}={value}" for name, value in defines.items()]
    run(INNO_SETUP, "/Q", *flags, HERE / "windows.iss")


def package_linux(dist: Path, out: Path) -> None:
    machine = os.uname().machine
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        tool = download(
            f"{APPIMAGE}/appimagetool/releases/download/1.9.1/appimagetool-{machine}.AppImage",
            APPIMAGE_TOOL[machine],
            root / "appimagetool",
        )
        runtime = download(
            f"{APPIMAGE}/type2-runtime/releases/download/20251108/runtime-{machine}",
            APPIMAGE_RUNTIME[machine],
            root / "runtime",
        )
        app = root / "AppDir"
        shutil.copytree(dist / NAME, app / "app", symlinks=True)
        shutil.copyfile(HERE / "icon.png", app / "eth-rescue.png")
        (app / "eth-rescue.desktop").write_text(DESKTOP_ENTRY)
        (app / "AppRun").write_text(APP_RUN)
        (app / "AppRun").chmod(0o755)
        # Build machines often lack FUSE, so the tool unpacks itself instead.
        run(tool, "--no-appstream", "--runtime-file", runtime, app, out,
            APPIMAGE_EXTRACT_AND_RUN="1", ARCH=machine)  # fmt: skip


PACKAGERS = {
    "darwin": (package_macos, ".dmg"),
    "win32": (package_windows, ".exe"),
    "linux": (package_linux, ".AppImage"),
}


def build_app(work: Path, config: Path) -> None:
    """`work` receives PyInstaller's folders."""
    dist = work / "dist"
    run(sys.executable, "-m", "PyInstaller", "--noconfirm", "--log-level", "WARN",
        "--distpath", dist, "--workpath", work / "build", HERE / "desktop.spec",
        UPDATE_CONFIG=str(config))  # fmt: skip
    run(executable(dist), "--self-test")


def package_app(out_dir: Path, work: Path) -> Path:
    package, suffix = PACKAGERS[sys.platform]
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir.resolve() / f"eth-rescue-{platform_name()}{suffix}"
    package(work / "dist", out)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    root = HERE.parent
    parser.add_argument("--out", type=Path, default=root / "dist/release")
    parser.add_argument("--work", type=Path, default=root)
    parser.add_argument("--config", type=Path, default=HERE / "update-config.json")
    parser.add_argument("--step", choices=("app", "package"), help="default: both")
    args = parser.parse_args()
    work = args.work.resolve()
    if args.step != "package":
        build_app(work, args.config.resolve())
    if args.step != "app":
        print(package_app(args.out, work))


if __name__ == "__main__":
    main()
