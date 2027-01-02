"""The key that installed apps check updates against. Whoever holds it can put code
on every user's machine, so GitHub only gives it to approved release runs.

  keygen           create the key once, and put its public half in update-config.json
  sign TAG DIR     write DIR/update.json for the builds in DIR (run by publish.yml)
  notes TAG        print the release notes: its CHANGELOG.md section and the footer"""

import argparse
import getpass
import hashlib
import json
import os
import re
from pathlib import Path

from Crypto.PublicKey import ECC
from Crypto.Signature import eddsa

from eth_rescue.desktop.update import VERSION_RE, verified_manifest

CONFIG = Path(__file__).resolve().parent / "update-config.json"
OLDEST_SAFE = CONFIG.with_name("oldest-safe-version.txt")
CHANGELOG = CONFIG.parents[1] / "CHANGELOG.md"
FOOTER = CONFIG.with_name("release-footer.md")
SECRETS = ("UPDATE_KEY", "UPDATE_KEY_PASSPHRASE")
KEY_FILE = Path.home() / ".config/eth-rescue/update-key.pem"
RELEASES = "https://github.com/mpeyfuss/eth-rescue/releases/download"
PLATFORMS = ("macos-arm64", "macos-x64", "windows-x64", "linux-x64")
PREFIX = "eth-rescue-"
PROTECTION = "PBKDF2WithHMAC-SHA512AndAES256-CBC"


def public_hex(key: ECC.EccKey) -> str:
    return key.public_key().export_key(format="raw").hex()


def sign_feed(
    key: ECC.EccKey,
    version: str,
    oldest_safe: str,
    packages: dict[str, Path],
    base_url: str,
) -> bytes:
    manifest = json.dumps(
        {
            "version": version,
            "oldest_safe_version": oldest_safe,
            "artifacts": {
                platform: {
                    "url": f"{base_url}/{path.name}",
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "size": path.stat().st_size,
                }
                for platform, path in packages.items()
            },
        }
    )
    signature = eddsa.new(key, "rfc8032").sign(manifest.encode())
    return json.dumps({"manifest": manifest, "signature": signature.hex()}).encode()


def keygen(_: argparse.Namespace) -> None:
    if KEY_FILE.exists():
        raise SystemExit(f"{KEY_FILE} already exists; not replacing it")
    passphrase = getpass.getpass("New passphrase for the update key: ")
    if len(passphrase) < 12 or passphrase != getpass.getpass("Again: "):
        raise SystemExit("Passphrases must match and have at least 12 characters")
    key = ECC.generate(curve="Ed25519")
    pem = key.export_key(
        format="PEM",
        passphrase=passphrase,
        protection=PROTECTION,
        prot_params={"iteration_count": 600_000},
    )
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as file:
        file.write(pem)
    config = json.loads(CONFIG.read_text()) | {"public_key": public_hex(key)}
    CONFIG.write_text(json.dumps(config, indent=2) + "\n")
    print(f"Key saved to {KEY_FILE}. Back it up with its passphrase: without it,")
    print("installed apps can never be updated again. Commit update-config.json, then")
    print("give GitHub its copy (the second command asks for the passphrase):")
    print(f"  gh secret set UPDATE_KEY --env release < {KEY_FILE}")
    print("  gh secret set UPDATE_KEY_PASSPHRASE --env release")


def _load_key() -> ECC.EccKey:
    pem, passphrase = (os.environ.get(name, "") for name in SECRETS)
    if not pem or not passphrase:
        raise SystemExit(f"Set {' and '.join(SECRETS)}")
    try:
        key = ECC.import_key(pem, passphrase=passphrase)
    except ValueError as e:
        raise SystemExit("The update key or its passphrase is wrong") from e
    if public_hex(key) != json.loads(CONFIG.read_text())["public_key"]:
        raise SystemExit("This key does not match update-config.json")
    return key


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def sign(args: argparse.Namespace) -> None:
    version = args.tag.removeprefix("v")
    oldest_safe = OLDEST_SAFE.read_text().strip()
    for value in (version, oldest_safe):
        if not VERSION_RE.fullmatch(value):
            raise SystemExit(f"{value} is not a version like 1.2.0")
    if _numbers(oldest_safe) > _numbers(version):
        raise SystemExit(
            f"oldest-safe-version.txt says {oldest_safe}, which is newer than {version}"
        )
    found = {
        p.stem.removeprefix(PREFIX): p for p in args.builds.iterdir() if p.is_file()
    }
    packages = {name: found[name] for name in PLATFORMS if name in found}
    if missing := set(PLATFORMS) - set(packages):
        raise SystemExit(f"There is no build for {', '.join(sorted(missing))}")
    key = _load_key()
    feed = sign_feed(key, version, oldest_safe, packages, f"{RELEASES}/{args.tag}")
    print(json.dumps(verified_manifest(feed, public_hex(key)), indent=2))
    (args.builds / "update.json").write_bytes(feed)


def release_notes(tag: str) -> str:
    sections = re.split(r"(?m)^## (v\S+)$", CHANGELOG.read_text("utf-8"))[1:]
    text = dict(zip(sections[::2], sections[1::2])).get(tag, "").strip()
    if not text:
        raise SystemExit(f"CHANGELOG.md has no notes for {tag}")
    return f"{text}\n\n{FOOTER.read_text('utf-8')}"


def notes(args: argparse.Namespace) -> None:
    print(release_notes(args.tag), end="")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(required=True)
    commands.add_parser("keygen").set_defaults(handler=keygen)
    signer = commands.add_parser("sign")
    signer.add_argument("tag", help="release tag, such as v1.2.0")
    signer.add_argument("builds", type=Path, help="folder with every platform's build")
    signer.set_defaults(handler=sign)
    noter = commands.add_parser("notes")
    noter.add_argument("tag")
    noter.set_defaults(handler=notes)
    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    main()
