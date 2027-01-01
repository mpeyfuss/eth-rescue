# Build with `make desktop-build`. PyInstaller only builds for the OS it runs on.
import os
import sys
from importlib.metadata import version

from PyInstaller.utils.hooks import collect_data_files, copy_metadata

NAME = "ETH Rescue"
VERSION = version("eth-rescue")
ICON = {"darwin": "icon.icns", "win32": "icon.ico"}.get(sys.platform)

# Unset for local builds, which get an ad hoc signature.
SIGN_IDENTITY = os.environ.get("MACOS_SIGN_IDENTITY") or None

UPDATE_CONFIG = os.environ.get("UPDATE_CONFIG", "update-config.json")

analysis = Analysis(
    ["entry.py"],
    datas=[
        *collect_data_files("eth_rescue.desktop"),
        *copy_metadata("eth-rescue"),
        (UPDATE_CONFIG, "eth_rescue/desktop"),
    ],
)
exe = EXE(
    PYZ(analysis.pure),
    analysis.scripts,
    exclude_binaries=True,
    name=NAME,
    console=False,
    icon=ICON,
    codesign_identity=SIGN_IDENTITY,
    entitlements_file="entitlements.plist" if SIGN_IDENTITY else None,
)
bundle = COLLECT(exe, analysis.binaries, analysis.datas, name=NAME)
if sys.platform == "darwin":
    app = BUNDLE(
        bundle,
        name=f"{NAME}.app",
        icon=ICON,
        bundle_identifier="com.marcopeyfuss.eth-rescue",
        version=VERSION,
        info_plist={
            "NSHighResolutionCapable": True,
            # App Nap would slow the block timing of a rescue in a hidden window.
            "NSAppSleepDisabled": True,
        },
    )
