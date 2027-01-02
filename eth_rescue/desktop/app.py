import os
import secrets
import sys
import threading
import time
from importlib.resources import files

import webview

from eth_rescue.desktop.bridge import Bridge
from eth_rescue.desktop.copies import OpenCopies
from eth_rescue.desktop.update import create_updater
from eth_rescue.session import app_version

SELF_TEST_TIMEOUT = 60
UPDATE_TEST_TIMEOUT = 120
SHOWN_VERSION = "document.getElementById('version').textContent"
CLICK_UPDATE = """(() => {
  const button = document.getElementById("install-update");
  if (button.offsetParent === null || button.disabled) return false;
  button.click();
  return true;
})()"""


def render_page() -> str:
    """One self-contained page. It is handed to the webview directly, so there is
    no local web server another program or website could reach, and the policy in
    index.html blocks every network request and every script but ours."""
    static = files("eth_rescue.desktop") / "static"
    page = (static / "index.html").read_text(encoding="utf-8")
    for name in ("style.css", "app.js"):
        page = page.replace(f"{{{{{name}}}}}", (static / name).read_text("utf-8"))
    return page.replace("{{nonce}}", secrets.token_urlsafe(16))


def _ask_save_path(window: webview.Window, filename: str) -> str | None:
    chosen = window.create_file_dialog(webview.FileDialog.SAVE, save_filename=filename)
    if not chosen:
        return None
    return chosen if isinstance(chosen, str) else chosen[0]


def create_window(**options) -> tuple[webview.Window, Bridge]:
    copies = OpenCopies()
    # If an update holds the lock, check_update and start try again.
    copies.join()
    bridge = Bridge(
        ask_save_path=lambda filename: _ask_save_path(window, filename),
        close_window=lambda: window.destroy(),
        updater=create_updater(app_version()),
        copies=copies,
    )
    window = webview.create_window(
        "ETH Rescue",
        html=render_page(),
        js_api=bridge,
        width=860,
        height=820,
        min_size=(560, 520),
        text_select=True,
        **options,
    )
    window.events.closing += bridge._allow_close
    return window, bridge


def _exit_after(seconds: float) -> None:
    """A page that never loads also blocks evaluate_js, so time it from outside."""
    watchdog = threading.Timer(seconds, os._exit, args=(1,))
    watchdog.daemon = True
    watchdog.start()


def _self_test(window: webview.Window) -> None:
    """Close the window once the page has reached Python, or exit 1. CI runs this
    on every OS, because a webview file missing from a build only shows up live."""
    expected = f"v{app_version()}"
    _exit_after(SELF_TEST_TIMEOUT)
    window.events.loaded.wait()
    while window.evaluate_js(SHOWN_VERSION) != expected:
        time.sleep(0.2)
    window.destroy()


def _update_test(window: webview.Window) -> None:
    """Click the update button as soon as it shows; installing closes the window."""
    _exit_after(UPDATE_TEST_TIMEOUT)
    window.events.loaded.wait()
    while not window.evaluate_js(CLICK_UPDATE):
        time.sleep(0.2)


def main() -> None:
    window, bridge = create_window()
    tests = {"--self-test": _self_test, "--update-test": _update_test}
    test = next((tests[flag] for flag in sys.argv[1:] if flag in tests), None)
    # Linux builds carry Qt; elsewhere the OS has its own webview.
    gui = "qt" if sys.platform == "linux" else None
    webview.start(test, window if test else None, gui=gui)
    # A page call that was in flight when the window closed never returns, and its
    # thread would keep the process alive.
    bridge._wait_for_install()
    os._exit(0)
