"""Try the updater without a release: build this version and a pretend 99.0.0 with
a throwaway key, serve the update from this computer, and open the old version.

--check clicks the button itself and exits 0 once the new version has started."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from build import NAME, run
from Crypto.PublicKey import ECC
from release import public_hex, sign_feed

from eth_rescue.desktop.update import platform_name

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ("eth_rescue", "packaging", "pyproject.toml", "uv.lock", "README.md")
SOURCES += ("LICENSE", ".python-version")
NEW_VERSION = "99.0.0"
# From AppId in windows.iss.
UNINSTALL_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    r"\{6F0C7C52-6B0B-4B7E-9C57-0E4B7C1D9A35}_is1"
)
CHECK_TIMEOUT = 150


class Feed(SimpleHTTPRequestHandler):
    """Every start of the app asks for update.json once."""

    starts = 0

    def do_GET(self):
        if self.path == "/update.json":
            Feed.starts += 1
        super().do_GET()

    def log_message(self, *args):
        pass


def _build(folder: Path, config: Path, new_version: str | None) -> Path:
    source = folder / "source"
    source.mkdir(parents=True)
    for name in SOURCES:
        copy = shutil.copytree if (ROOT / name).is_dir() else shutil.copyfile
        copy(ROOT / name, source / name)
    if new_version:
        project = source / "pyproject.toml"
        text = re.sub(r'(?m)^version = ".*"$', f'version = "{new_version}"', project.read_text("utf-8"), count=1)  # fmt: skip
        project.write_text(text, "utf-8")
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    subprocess.run(
        ["uv", "run", "--project", str(source), "--extra", "desktop", "--group"]
        + ["bundle", "python", str(source / "packaging/build.py")]
        + [
            "--out",
            str(folder / "out"),
            "--work",
            str(folder),
            "--config",
            str(config),
        ],
        check=True,
        env=env,
        cwd=source,
    )
    [package] = (folder / "out").iterdir()
    return package


def _install(package: Path, folder: Path) -> Path:
    """Install the old version the way a user would; returns what to run."""
    folder.mkdir()
    if sys.platform == "darwin":
        mount = folder / "mount"
        run("hdiutil", "attach", package, "-nobrowse", "-readonly",
            "-mountpoint", mount)  # fmt: skip
        try:
            run("ditto", mount / f"{NAME}.app", folder / f"{NAME}.app")
        finally:
            run("hdiutil", "detach", "-quiet", mount)
        return folder / f"{NAME}.app/Contents/MacOS/{NAME}"
    if sys.platform == "win32":
        run(package, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/DIR={folder}")
        return folder / f"{NAME}.exe"
    image = folder / package.name
    shutil.copyfile(package, image)
    image.chmod(0o755)
    return image


def _windows_install_exists() -> bool:
    if sys.platform != "win32":
        return False
    import winreg

    try:
        winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY).Close()
    except FileNotFoundError:
        return False
    return True


def _uninstall(folder: Path) -> None:
    """Windows remembers the demo outside its folder, as it would a real install."""
    if not _windows_install_exists():
        return
    run(folder / "unins000.exe", "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART")
    deadline = time.monotonic() + 30
    while _windows_install_exists():
        if time.monotonic() > deadline:
            raise SystemExit("The demo is still listed in Windows' installed apps.")
        time.sleep(0.5)


def _is_new(app: Path, new_package: Path) -> bool:
    if sys.platform == "linux":
        return app.read_bytes() == new_package.read_bytes()
    root = app.parents[1] if sys.platform == "darwin" else app.parent
    return any(root.rglob(f"eth_rescue-{NEW_VERSION}.dist-info"))


def _close(folder: Path) -> None:
    if sys.platform == "win32":
        # By path: another build of the app may be open.
        ours = "$_.Path -and $_.Path.StartsWith($env:DEMO_FOLDER, 'OrdinalIgnoreCase')"
        command = ["powershell", "-NoProfile", "-Command"]
        command += [f"Get-Process | Where-Object {{ {ours} }} | Stop-Process -Force"]
    else:
        command = ["pkill", "-f", str(folder)]
    env = os.environ | {"DEMO_FOLDER": str(folder) + os.sep}
    subprocess.run(command, capture_output=True, env=env)


def _check(app: Path, new_package: Path) -> None:
    started = subprocess.run([app, "--update-test"], timeout=CHECK_TIMEOUT)
    deadline = time.monotonic() + CHECK_TIMEOUT
    while Feed.starts < 2 and time.monotonic() < deadline:
        time.sleep(0.5)
    if started.returncode or Feed.starts < 2 or not _is_new(app, new_package):
        raise SystemExit(
            f"Update failed: exit {started.returncode}, {Feed.starts} start(s), "
            f"replaced: {_is_new(app, new_package)}"
        )
    print("Updated and restarted.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if _windows_install_exists():
        raise SystemExit(
            "ETH Rescue is installed on this computer, and the demo would replace "
            "it. Uninstall it first, or run the demo on another computer."
        )
    with tempfile.TemporaryDirectory(
        prefix="eth-rescue-demo-", ignore_cleanup_errors=True
    ) as name:
        folder = Path(name).resolve()
        served = folder / "served"
        served.mkdir()
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            lambda *a: Feed(*a, directory=served),
        )
        url = f"http://127.0.0.1:{server.server_port}"
        Thread(target=server.serve_forever, daemon=True).start()

        key = ECC.generate(curve="Ed25519")
        config = folder / "update-config.json"
        config.write_text(
            json.dumps(
                {"feed_url": f"{url}/update.json", "public_key": public_hex(key)}
            )
        )
        print("Building both versions…", flush=True)
        with ThreadPoolExecutor() as pool:
            old = pool.submit(_build, folder / "old", config, None)
            new = pool.submit(_build, folder / "new", config, NEW_VERSION)
        package = Path(shutil.copy(new.result(), served))
        feed = sign_feed(key, NEW_VERSION, "0.0.1", {platform_name(): package}, url)
        # Only now, so the builds' own self-tests are not offered the update.
        (served / "update.json").write_bytes(feed)
        Feed.starts = 0

        app = _install(old.result(), folder / "installed")
        try:
            if args.check:
                _check(app, package)
                return
            print("Opening the old version. Click “Update and restart”.")
            subprocess.Popen([app])
            input("Press Enter here when you are done to close it and clean up. ")
        finally:
            _close(folder / "installed")
            _uninstall(folder / "installed")


if __name__ == "__main__":
    main()
