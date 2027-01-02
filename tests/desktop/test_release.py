import importlib.util
import json
import tomllib
from argparse import Namespace
from pathlib import Path

import pytest
from Crypto.PublicKey import ECC

from eth_rescue.desktop.update import verified_manifest

SCRIPT = Path(__file__).parents[2] / "packaging/release.py"
PASSPHRASE = "a long test passphrase"


@pytest.fixture
def release(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("release", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config = tmp_path / "update-config.json"
    config.write_text('{"feed_url": "https://example.com", "public_key": ""}')
    monkeypatch.setattr(module, "CONFIG", config)
    monkeypatch.setattr(module, "KEY_FILE", tmp_path / "update-key.pem")
    monkeypatch.setattr(module.getpass, "getpass", lambda prompt: PASSPHRASE)
    module.keygen(Namespace())
    monkeypatch.setenv("UPDATE_KEY", module.KEY_FILE.read_text())
    monkeypatch.setenv("UPDATE_KEY_PASSPHRASE", PASSPHRASE)
    return module


@pytest.fixture
def builds(tmp_path, release):
    folder = tmp_path / "builds"
    folder.mkdir()
    for platform in release.PLATFORMS:
        (folder / f"eth-rescue-{platform}.bin").write_bytes(platform.encode())
    return folder


def test_sign_writes_an_update_that_installed_apps_accept(release, builds):
    release.sign(Namespace(tag="v1.2.0", builds=builds))

    public_key = json.loads(release.CONFIG.read_text())["public_key"]
    manifest = verified_manifest((builds / "update.json").read_bytes(), public_key)
    assert manifest["version"] == "1.2.0"
    assert set(manifest["artifacts"]) == set(release.PLATFORMS)
    assert manifest["artifacts"]["linux-x64"]["url"].endswith(
        "/releases/download/v1.2.0/eth-rescue-linux-x64.bin"
    )


def test_sign_refuses_a_release_with_a_platform_missing(release, builds):
    (builds / "eth-rescue-windows-x64.bin").unlink()

    with pytest.raises(SystemExit, match="no build for windows-x64"):
        release.sign(Namespace(tag="v1.2.0", builds=builds))


def test_sign_refuses_a_key_the_apps_do_not_trust(release, builds, monkeypatch):
    other = ECC.generate(curve="Ed25519").export_key(
        format="PEM", passphrase=PASSPHRASE, protection=release.PROTECTION
    )
    monkeypatch.setenv("UPDATE_KEY", other)

    with pytest.raises(SystemExit, match="does not match"):
        release.sign(Namespace(tag="v1.2.0", builds=builds))
    assert not (builds / "update.json").exists()


def test_sign_refuses_a_safety_floor_newer_than_the_release(
    release, builds, tmp_path, monkeypatch
):
    floor = tmp_path / "oldest-safe-version.txt"
    floor.write_text("1.10.0\n")
    monkeypatch.setattr(release, "OLDEST_SAFE", floor)

    with pytest.raises(SystemExit, match="newer than 1.9.0"):
        release.sign(Namespace(tag="v1.9.0", builds=builds))
    assert not (builds / "update.json").exists()


def test_the_current_version_has_release_notes(release):
    project = tomllib.loads((SCRIPT.parents[1] / "pyproject.toml").read_text("utf-8"))
    notes = release.release_notes(f"v{project['project']['version']}")

    assert "eth-rescue-windows-x64.exe" in notes
    assert "\n## " not in notes


def test_a_version_without_notes_is_refused(release):
    with pytest.raises(SystemExit, match="no notes for v0.0.1"):
        release.release_notes("v0.0.1")
