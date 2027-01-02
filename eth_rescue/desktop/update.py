"""Updates for the installed app. A release carries `update.json`, signed with a
key that only approved release runs can use, so changing the release files is not
enough to get code onto anyone's machine. Only whole files are replaced: the
.app, the AppImage, or whatever the Windows installer owns."""

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from Crypto.Signature import eddsa

from eth_rescue.session import LOCAL_HOSTS

CONFIG_FILE = "update-config.json"
MAX_FEED_BYTES = 64 * 1024
TIMEOUT = 15
CHUNK = 1024 * 256
VERSION_RE = re.compile(r"\d{1,6}\.\d{1,6}\.\d{1,6}")
NEW_APP, OLD_APP = ".eth-rescue-new.app", ".eth-rescue-old.app"

type Progress = Callable[[float], None]


class UpdateError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    feed_url: str
    public_key: str


@dataclass(frozen=True)
class Update:
    version: str
    # The running version is older than the oldest one still safe to use.
    required: bool
    url: str
    sha256: str
    size: int


def load_config() -> Config | None:
    """Only packaged apps have one; running from source never updates."""
    path = files("eth_rescue.desktop") / CONFIG_FILE
    if not getattr(sys, "frozen", False) or not path.is_file():
        return None
    config = Config(**json.loads(path.read_text(encoding="utf-8")))
    return config if config.public_key else None


def platform_name() -> str:
    system = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
    machine = platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(machine, machine)
    return f"{system}-{arch}"


def _version(text: Any) -> tuple[int, ...]:
    if not isinstance(text, str) or not VERSION_RE.fullmatch(text):
        raise UpdateError("The update information has an invalid version.")
    return tuple(int(part) for part in text.split("."))


def _get(url: str) -> requests.Response:
    parts = urlsplit(url)
    if parts.scheme != "https" and parts.hostname not in LOCAL_HOSTS:
        raise UpdateError("Updates must be downloaded over https.")
    response = requests.get(url, stream=True, timeout=TIMEOUT)
    response.raise_for_status()
    return response


def verified_manifest(feed: bytes, public_key: str) -> dict[str, Any]:
    """The signature covers the exact manifest text, so nothing is parsed out of
    it before the check."""
    try:
        envelope = json.loads(feed)
        text, signature = envelope["manifest"], bytes.fromhex(envelope["signature"])
        key = eddsa.import_public_key(bytes.fromhex(public_key))
        eddsa.new(key, "rfc8032").verify(text.encode(), signature)
        return json.loads(text)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise UpdateError("The update information is not signed correctly.") from e


def select_update(manifest: dict[str, Any], current: str, target: str) -> Update | None:
    """None when there is nothing newer for this platform."""
    try:
        version, oldest_safe = manifest["version"], manifest["oldest_safe_version"]
        artifact = manifest["artifacts"].get(target)
        newer = _version(version) > _version(current)
        required = _version(current) < _version(oldest_safe)
        if not newer or artifact is None:
            return None
        return Update(
            version=version,
            required=required,
            url=str(artifact["url"]),
            sha256=str(artifact["sha256"]),
            size=int(artifact["size"]),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise UpdateError("The update information is incomplete.") from e


def check(config: Config, current: str) -> Update | None:
    try:
        with _get(config.feed_url) as response:
            feed = b""
            for chunk in response.iter_content(MAX_FEED_BYTES):
                feed += chunk
                if len(feed) > MAX_FEED_BYTES:
                    raise UpdateError("The update information is too large.")
    except requests.RequestException as e:
        raise UpdateError("Could not check for updates.") from e
    manifest = verified_manifest(feed, config.public_key)
    return select_update(manifest, current, platform_name())


def download(update: Update, path: Path, progress: Progress) -> None:
    digest, received = hashlib.sha256(), 0
    try:
        with _get(update.url) as response, path.open("xb") as file:
            for chunk in response.iter_content(CHUNK):
                received += len(chunk)
                if received > update.size:
                    raise UpdateError("The download is larger than it should be.")
                digest.update(chunk)
                file.write(chunk)
                progress(received / update.size)
    except requests.RequestException as e:
        raise UpdateError("The download failed. Try again.") from e
    if received != update.size or digest.hexdigest() != update.sha256:
        raise UpdateError("The download does not match the signed release.")


def _run(*command: str | Path) -> None:
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        raise UpdateError(f"Could not install the update ({command[0]}).") from e


def mount_image(package: Path, folder: Path) -> None:
    """macOS sometimes refuses with "Resource temporarily unavailable"."""
    for wait in (2, 5, None):
        try:
            return _run("/usr/bin/hdiutil", "attach", package, "-nobrowse",
                        "-readonly", "-noautoopen", "-mountpoint", folder)  # fmt: skip
        except UpdateError:
            if wait is None:
                raise
            time.sleep(wait)


def _relaunch(*command: str | Path) -> None:
    """Start a process that outlives this one and unpacks its own libraries."""
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    # PyInstaller points this at the bundle and keeps the user's value beside it.
    original = env.pop("LD_LIBRARY_PATH_ORIG", None)
    env.pop("LD_LIBRARY_PATH", None)
    if original:
        env["LD_LIBRARY_PATH"] = original
    subprocess.Popen(
        command,
        env=env,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class MacInstaller:
    suffix = ".dmg"

    def __init__(self, app: Path):
        self.app = app

    def blocker(self) -> str | None:
        if "/AppTranslocation/" in str(self.app) or self.app.is_relative_to("/Volumes"):
            return (
                "Move ETH Rescue to your Applications folder first, then open it there."
            )
        if not os.access(self.app.parent, os.W_OK):
            return f"You don't have permission to change {self.app.parent}."
        return None

    def clean_up(self) -> None:
        for name in (OLD_APP, NEW_APP):
            shutil.rmtree(self.app.parent / name, ignore_errors=True)

    def install(self, package: Path) -> None:
        new, old = self.app.parent / NEW_APP, self.app.parent / OLD_APP
        self.clean_up()
        mount = package.parent / "mount"
        mount.mkdir()
        mount_image(package, mount)
        try:
            _run("/usr/bin/ditto", mount / "ETH Rescue.app", new)
        finally:
            subprocess.run(
                ["/usr/bin/hdiutil", "detach", str(mount), "-force"],
                capture_output=True,
            )
        _run("/usr/bin/codesign", "--verify", "--deep", "--strict", new)
        # Renames within one folder: the app is always either version, whole.
        self.app.rename(old)
        try:
            new.rename(self.app)
        except OSError:
            old.rename(self.app)
            raise

    def relaunch(self) -> None:
        _relaunch("/usr/bin/open", "-n", self.app)


class AppImageInstaller:
    suffix = ".AppImage"

    def __init__(self, image: Path):
        self.image = image

    def blocker(self) -> str | None:
        if not os.access(self.image.parent, os.W_OK):
            return f"You don't have permission to change {self.image.parent}."
        return None

    def clean_up(self) -> None:
        self._new.unlink(missing_ok=True)

    @property
    def _new(self) -> Path:
        return self.image.with_name(f".{self.image.name}.new")

    def install(self, package: Path) -> None:
        shutil.copyfile(package, self._new)
        self._new.chmod(0o755)
        self._new.replace(self.image)

    def relaunch(self) -> None:
        _relaunch(self.image)


class WindowsInstaller:
    """The Inno Setup installer closes this app, replaces it and reopens it."""

    suffix = ".exe"

    def __init__(self) -> None:
        self._setup: Path | None = None

    def blocker(self) -> str | None:
        return None

    def clean_up(self) -> None:
        pass

    def install(self, package: Path) -> None:
        self._setup = package

    def relaunch(self) -> None:
        _relaunch(
            self._setup, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/RELAUNCH=1"
        )


type Installer = MacInstaller | AppImageInstaller | WindowsInstaller


def find_installer() -> Installer | None:
    """How this copy of the app was installed; None if it can't replace itself."""
    executable = Path(sys.executable)
    if sys.platform == "darwin" and executable.parents[2].suffix == ".app":
        return MacInstaller(executable.parents[2])
    if sys.platform == "win32" and (executable.parent / "unins000.exe").exists():
        return WindowsInstaller()
    if sys.platform == "linux" and (image := os.environ.get("APPIMAGE")):
        return AppImageInstaller(Path(image))
    return None


class Updater:
    def __init__(self, config: Config, current: str, installer: Installer | None):
        self._config = config
        self._current = current
        self._installer = installer
        self._update: Update | None = None
        self._cancelled = False
        self.progress = 0.0

    def check(self) -> Update | None:
        if self._installer is not None:
            self._installer.clean_up()
        self._update = check(self._config, self._current)
        return self._update

    def blocker(self) -> str | None:
        if self._installer is None:
            return "This copy can't update itself. Download the new version instead."
        return self._installer.blocker()

    def install(self) -> str:
        """Download, verify and put the update in place; returns its version.
        `relaunch` starts it."""
        if self._update is None:
            raise UpdateError("There is no update to install.")
        if reason := self.blocker():
            raise UpdateError(reason)
        # Left behind on Windows, where the installer still has to run from it.
        folder = Path(tempfile.mkdtemp(prefix="eth-rescue-update-"))
        package = folder / f"update{self._installer.suffix}"
        try:
            download(self._update, package, self._set_progress)
            self._installer.install(package)
        except OSError as e:
            raise UpdateError(f"Could not install the update: {e.strerror or e}") from e
        finally:
            if not isinstance(self._installer, WindowsInstaller):
                shutil.rmtree(folder, ignore_errors=True)
        return self._update.version

    def cancel(self) -> None:
        self._cancelled = True

    def _set_progress(self, done: float) -> None:
        if self._cancelled:
            raise UpdateError("The update was cancelled.")
        self.progress = done

    def relaunch(self) -> None:
        if not self._cancelled:
            self._installer.relaunch()


def create_updater(current: str) -> Updater | None:
    config = load_config()
    return None if config is None else Updater(config, current, find_installer())
