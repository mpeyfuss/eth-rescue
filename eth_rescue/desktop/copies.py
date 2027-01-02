"""Every open copy of the app shares this lock, and an update needs it alone:
replacing the app's files breaks the other copies, or on Windows closes them."""

import os
import sys
import time
from contextlib import suppress
from pathlib import Path

if sys.platform == "win32":
    import msvcrt

    # Windows only has exclusive locks here, so each copy locks one of these bytes.
    MAX_COPIES = 64

    def _lock(fd: int, alone: bool) -> bool:
        for start in [0] if alone else range(MAX_COPIES):
            os.lseek(fd, start, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, MAX_COPIES if alone else 1)
                os.lseek(fd, start, os.SEEK_SET)
                return True
            except PermissionError:
                continue
        return False

    def _unlock(fd: int, alone: bool) -> None:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, MAX_COPIES if alone else 1)

else:
    import fcntl

    def _lock(fd: int, alone: bool) -> bool:
        kind = fcntl.LOCK_EX if alone else fcntl.LOCK_SH
        try:
            fcntl.flock(fd, kind | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _unlock(fd: int, alone: bool) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


# Longer than an installer needs, so a copy opened while one runs is caught too.
INSTALL_SECONDS = 60


def _default_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
    return Path(base or Path.home() / ".cache") / "eth-rescue.lock"


class OpenCopies:
    def __init__(self, path: Path | None = None):
        self._path = path or _default_path()
        self._replaced = self._path.with_suffix(".updated")
        self._opened = time.time()
        self._fd: int | None = None
        self._held: str | None = None

    def join(self) -> bool:
        """False while another copy is installing an update."""
        try:
            return self._hold("shared")
        except OSError:  # an unusable lock file must not stop a rescue
            return True

    def take_over(self) -> bool:
        """False while another copy is open."""
        return self._hold("alone")

    def record_update(self, version: str) -> None:
        """Call before giving up the lock, so copies opened meanwhile find out."""
        with suppress(OSError):
            self._replaced.write_text(version, encoding="utf-8")

    def replaced(self, version: str) -> bool:
        """Whether an update replaced this copy, of `version`, since it opened. An
        older record is ignored: that installer may have failed, and the version
        that is still there must be able to run."""
        try:
            recorded = self._replaced.stat().st_mtime
            newest = self._replaced.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        return newest != version and recorded > self._opened - INSTALL_SECONDS

    def _hold(self, wanted: str) -> bool:
        if self._held == wanted:
            return True
        if self._fd is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        if self._held is not None:
            _unlock(self._fd, self._held == "alone")
            self._held = None
        if not _lock(self._fd, wanted == "alone"):
            return False
        self._held = wanted
        return True
