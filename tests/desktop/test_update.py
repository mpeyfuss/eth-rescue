import hashlib
import json
import os
import sys
from threading import Event, Thread

import pytest
from Crypto.PublicKey import ECC
from Crypto.Signature import eddsa

from eth_rescue.desktop import update
from eth_rescue.desktop.bridge import Bridge
from eth_rescue.desktop.copies import OpenCopies
from eth_rescue.desktop.update import (
    AppImageInstaller,
    Config,
    MacInstaller,
    Update,
    UpdateError,
    Updater,
    select_update,
    verified_manifest,
)

KEY = ECC.generate(curve="Ed25519")
PUBLIC = KEY.public_key().export_key(format="raw").hex()
PACKAGE = b"new version" * 1000
TARGET = update.platform_name()


def _manifest(**overrides) -> dict:
    artifact = {
        "url": "https://example.com/app",
        "sha256": hashlib.sha256(PACKAGE).hexdigest(),
        "size": len(PACKAGE),
    }
    return {
        "version": "1.10.0",
        "oldest_safe_version": "1.0.0",
        "artifacts": {TARGET: artifact},
    } | overrides


def _feed(manifest, key=KEY) -> bytes:
    text = json.dumps(manifest)
    signature = eddsa.new(key, "rfc8032").sign(text.encode())
    return json.dumps({"manifest": text, "signature": signature.hex()}).encode()


class Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start : start + size]


@pytest.fixture
def serve(monkeypatch):
    def serve(feed, package=PACKAGE):
        bodies = {"https://example.com/feed": feed, "https://example.com/app": package}
        monkeypatch.setattr(update, "_get", lambda url: Response(bodies[url]))

    return serve


@pytest.fixture
def image(tmp_path):
    path = tmp_path / "app.AppImage"
    path.write_bytes(b"old version")
    return path


def _updater(image):
    return Updater(
        Config("https://example.com/feed", PUBLIC), "1.9.0", AppImageInstaller(image)
    )


def test_signed_manifest_is_accepted():
    assert verified_manifest(_feed(_manifest()), PUBLIC) == _manifest()


def _tampered():
    envelope = json.loads(_feed(_manifest()))
    envelope["manifest"] = envelope["manifest"].replace("1.10.0", "1.11.0")
    return json.dumps(envelope).encode()


@pytest.mark.parametrize(
    "feed",
    [
        _feed(_manifest(), ECC.generate(curve="Ed25519")),
        _tampered(),
        b"",
        b"[]",
        b"{}",
        b"not json",
        b'{"manifest": "{}", "signature": "zz"}',
        b'{"manifest": 1, "signature": ""}',
    ],
)
def test_unsigned_or_altered_feeds_are_rejected(feed):
    with pytest.raises(UpdateError, match="not signed"):
        verified_manifest(feed, PUBLIC)


@pytest.mark.parametrize(
    ("current", "offered"),
    [("1.9.0", True), ("1.10.0", False), ("1.11.0", False), ("2.0.0", False)],
)
def test_only_newer_versions_are_offered(current, offered):
    assert (select_update(_manifest(), current, TARGET) is not None) is offered


def test_versions_below_the_oldest_safe_one_require_the_update():
    manifest = _manifest(oldest_safe_version="1.9.5")

    assert select_update(manifest, "1.9.0", TARGET).required
    assert not select_update(manifest, "1.9.5", TARGET).required


def test_no_build_for_this_platform_is_no_update():
    assert select_update(_manifest(), "1.9.0", "plan9-mips") is None


@pytest.mark.parametrize("broken", [{"version": "latest"}, {"artifacts": []}])
def test_malformed_manifest_is_a_clean_error(broken):
    with pytest.raises(UpdateError):
        select_update(_manifest(**broken), "1.9.0", TARGET)


@pytest.mark.parametrize("url", ["http://example.com/x", "file:///etc/passwd"])
def test_plain_http_is_refused(url):
    with pytest.raises(UpdateError, match="https"):
        update._get(url)


def test_update_replaces_the_appimage(serve, image):
    serve(_feed(_manifest()))
    updater = _updater(image)

    assert updater.check() == Update(
        "1.10.0",
        False,
        "https://example.com/app",
        hashlib.sha256(PACKAGE).hexdigest(),
        len(PACKAGE),
    )
    updater.install()

    assert image.read_bytes() == PACKAGE
    assert image.stat().st_mode & 0o100
    assert updater.progress == 1
    assert list(image.parent.iterdir()) == [image]


@pytest.mark.parametrize("package", [PACKAGE[:-1], PACKAGE + b"!", PACKAGE[:-1] + b"!"])
def test_a_download_that_differs_from_the_signed_one_changes_nothing(
    serve, image, package
):
    serve(_feed(_manifest()), package)
    updater = _updater(image)
    updater.check()

    with pytest.raises(UpdateError):
        updater.install()

    assert image.read_bytes() == b"old version"


def test_cancelling_stops_the_download(serve, image):
    serve(_feed(_manifest()))
    updater = _updater(image)
    updater.check()
    updater.cancel()

    with pytest.raises(UpdateError, match="cancelled"):
        updater.install()
    assert image.read_bytes() == b"old version"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_mac_app_run_from_the_disk_image_must_be_moved_first(tmp_path):
    from pathlib import Path

    inside = MacInstaller(Path("/Volumes/ETH Rescue/ETH Rescue.app"))
    assert "Applications" in inside.blocker()
    assert MacInstaller(tmp_path / "ETH Rescue.app").blocker() is None


def test_running_from_source_never_updates():
    assert update.load_config() is None


class SlowUpdater:
    progress = 0.5

    def __init__(self):
        self.started, self.release = Event(), Event()
        self.cancelled = self.relaunched = False

    def install(self):
        self.started.set()
        self.release.wait(5)
        if self.cancelled:
            raise UpdateError("The update was cancelled.")
        return "99.0.0"

    def cancel(self):
        self.cancelled = True
        self.release.set()

    def relaunch(self):
        self.relaunched = True


@pytest.fixture
def installing():
    updater, closed = SlowUpdater(), Event()
    bridge = Bridge(lambda name: None, closed.set, updater)
    replies = []
    thread = Thread(target=lambda: replies.append(bridge.install_update()))
    thread.start()
    updater.started.wait(5)
    yield bridge, updater, closed, thread, replies
    updater.release.set()
    thread.join(5)


def test_no_rescue_starts_while_an_update_installs(installing):
    bridge, updater, closed, thread, _ = installing
    assert "update" in bridge.start("run", "", "flashbots")["error"]
    assert "error" in bridge.install_update()

    updater.release.set()
    thread.join(5)
    assert updater.relaunched and closed.is_set()


def test_closing_during_an_update_cancels_it(installing):
    bridge, updater, closed, thread, replies = installing

    assert bridge._allow_close()
    bridge._wait_for_install()
    thread.join(5)

    assert replies == [{"error": "The update was cancelled."}]
    assert not updater.relaunched and not closed.is_set()


def test_update_is_refused_while_a_rescue_runs():
    class Running:
        running = True

    bridge = Bridge(lambda name: None, lambda: None, SlowUpdater())
    bridge._run = Running()

    assert bridge.install_update() == {"error": "A rescue is still running."}


def test_update_is_refused_while_another_copy_is_open(tmp_path):
    updater, closed = SlowUpdater(), Event()
    updater.release.set()
    mine, other = (OpenCopies(tmp_path / "lock") for _ in range(2))
    assert mine.join() and other.join()
    bridge = Bridge(lambda name: None, closed.set, updater, mine)

    assert "every other" in bridge.install_update()["error"]
    assert not updater.started.is_set()

    os.close(other._fd)  # as when that copy exits
    assert bridge.install_update() == {}
    assert updater.relaunched
    assert other.replaced("1.2.0") and not OpenCopies(mine._path).replaced("99.0.0")


def test_a_new_copy_checks_for_updates_only_once_the_old_one_closed(tmp_path):
    class Checks(SlowUpdater):
        def check(self):
            self.started.set()

    updater = Checks()
    mine, old = (OpenCopies(tmp_path / "lock") for _ in range(2))
    assert old.take_over()
    bridge = Bridge(lambda name: None, lambda: None, updater, mine)
    thread = Thread(target=bridge.check_update)
    thread.start()

    assert not updater.started.wait(0.5)
    old.join()
    thread.join(5)
    assert updater.started.is_set()


def test_a_failed_update_lets_other_copies_run_again(tmp_path):
    updater = SlowUpdater()
    updater.cancel()
    mine, other = (OpenCopies(tmp_path / "lock") for _ in range(2))
    bridge = Bridge(lambda name: None, lambda: None, updater, mine)

    assert "cancelled" in bridge.install_update()["error"]
    assert other.join()


@pytest.mark.parametrize("failures, mounted", [(2, True), (3, False)])
def test_mounting_an_update_is_retried(monkeypatch, tmp_path, failures, mounted):
    calls = []

    def attach(*command):
        calls.append(command)
        if len(calls) <= failures:
            raise update.UpdateError("busy")

    monkeypatch.setattr(update, "_run", attach)
    monkeypatch.setattr(update.time, "sleep", lambda _: None)

    if mounted:
        update.mount_image(tmp_path / "app.dmg", tmp_path)
    else:
        with pytest.raises(update.UpdateError):
            update.mount_image(tmp_path / "app.dmg", tmp_path)
    assert len(calls) == 3
