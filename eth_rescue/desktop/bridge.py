"""The functions the page can call. pywebview exposes every public method, runs
each call on its own thread, and sends exceptions to the page, so expected
problems are returned as {"error": ...} and never include a key."""

import os
import time
from collections.abc import Callable
from contextlib import suppress
from decimal import Decimal
from pathlib import Path
from threading import Event, Lock
from typing import Any

from eth_account import Account
from eth_utils import to_hex

from eth_rescue import ui
from eth_rescue.desktop.copies import OpenCopies
from eth_rescue.desktop.run import RescueRun
from eth_rescue.desktop.update import Updater, UpdateError
from eth_rescue.engine import HIGH_PRIORITY_FEE_GWEI
from eth_rescue.networks import NETWORKS, PRIVATE_RPCS
from eth_rescue.plan import Plan, PlanError, expand, parse_plan
from eth_rescue.session import (
    FLASHBOTS,
    Accounts,
    RescueOptions,
    SessionError,
    app_version,
    compromised_account,
    gas_account,
)

DEBUG_FILE = "eth-rescue-debug.ndjson"
QUIT_TIMEOUT = 10
INSTALL_TIMEOUT = 60

type Reply = dict[str, Any]
BUSY: Reply = {"error": "A rescue is still running."}


def _summary(plan: Plan) -> Reply:
    fee = plan.options.priority_fee_gwei
    return {
        "network": NETWORKS[plan.network]["label"],
        "compromised": plan.compromised,
        "destination": plan.destination,
        "gas_wallet": plan.gas_wallet,
        "priority_fee_gwei": fee,
        "high_priority_fee": Decimal(fee) > HIGH_PRIORITY_FEE_GWEI,
        "max_blocks": plan.options.max_blocks,
        "legacy_fallback": plan.options.legacy_fallback,
        "actions": [
            {
                "title": ui.plain(
                    action.get("description") or action["function_signature"]
                ),
                "contract": action["address"],
                "call": ui.plain(ui.describe_call(action)),
                "custom": action.get("custom", False),
            }
            for action in expand(plan)
        ],
    }


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        with suppress(OSError):  # some drives have no permissions to set
            os.fchmod(fd, 0o600)  # an existing file keeps its own otherwise
        file.write(text)


class Bridge:
    def __init__(
        self,
        ask_save_path: Callable[[str], str | None],
        close_window: Callable[[], None],
        updater: Updater | None = None,
        copies: OpenCopies | None = None,
    ):
        self._ask_save_path = ask_save_path
        self._close_window = close_window
        self._updater = updater
        self._copies = copies
        self._updating = False
        self._not_installing = Event()
        self._not_installing.set()
        self._lock = Lock()
        self._plan: Plan | None = None
        self._accounts: Accounts | None = None
        self._run: RescueRun | None = None
        self._close_requested = False
        self._quitting = False

    def _busy(self) -> bool:
        return self._run is not None and self._run.running

    def _allow_close(self) -> bool:
        """Closing mid-rescue asks in the page first."""
        if self._updating and self._updater is not None:
            self._updater.cancel()
        if self._quitting or not self._busy():
            return True
        self._close_requested = True
        return False

    def info(self) -> Reply:
        return {
            "version": app_version(),
            "submit_via": [FLASHBOTS, *PRIVATE_RPCS],
        }

    def load_plan(self, text: str) -> Reply:
        with self._lock:
            if self._busy():
                return BUSY
            try:
                plan = parse_plan(text)
            except PlanError as e:
                return {"error": ui.plain(e)}
            self._plan, self._accounts = plan, None
            return {"plan": _summary(plan)}

    def enter_keys(self, compromised: str, gas: str) -> Reply:
        """Keys stay in this process's memory until another plan is loaded,
        they are forgotten, or the app closes."""
        with self._lock:
            if self._busy():
                return BUSY
            if self._plan is None:
                return {"error": "Load a plan first."}
            errors, accounts = {}, {}
            for name, read, key in (
                ("compromised", compromised_account, compromised),
                ("gas", gas_account, gas),
            ):
                try:
                    accounts[name] = read(self._plan, key)
                except SessionError as e:
                    errors[name] = str(e)
            if errors:
                return {"errors": errors}
            self._accounts = (accounts["compromised"], accounts["gas"])
            return {"gas_wallet": accounts["gas"].address}

    def forget_keys(self) -> Reply:
        with self._lock:
            if self._busy():
                return BUSY
            self._accounts = None
            return {}

    def new_gas_wallet(self) -> Reply:
        account = Account.create()
        return {"address": account.address, "key": to_hex(account.key)}

    def start(self, command: str, rpc: str, submit_via: str) -> Reply:
        with self._lock:
            if self._busy():
                return BUSY
            if self._updating:
                return {"error": "An update is being installed."}
            if self._plan is None or self._accounts is None:
                return {"error": "Load a plan and enter both keys first."}
            if command not in ("simulate", "run"):
                return {"error": "Unknown command."}
            if submit_via not in (FLASHBOTS, *PRIVATE_RPCS):
                return {"error": "Unknown submission route."}
            if self._copies is not None and not self._copies.join():
                return {
                    "error": "Another ETH Rescue window is installing an update. "
                    "Close it, or wait for it to finish."
                }
            if self._copies is not None and self._copies.replaced(app_version()):
                return {
                    "error": "ETH Rescue was just updated. Close this window, wait a "
                    "minute, then open it again and load your plan."
                }
            options = RescueOptions(rpc=rpc.strip() or None, submit_via=submit_via)
            self._close_requested = False
            self._run = RescueRun(command, self._plan, self._accounts, options)
            self._run.start()
            return {}

    def poll(self, cursor: int) -> Reply:
        """Events from `cursor` on, and what the run needs from the user."""
        run = self._run
        if run is None:
            return {"error": "Nothing is running."}
        # Read before the events, so a finished run's last events are included.
        code = run.code
        close_requested, self._close_requested = self._close_requested, False
        return {
            "events": run.events[cursor:],
            "awaiting_answer": run.awaiting_answer,
            "stopping": run.stopping,
            "close_requested": close_requested,
            "code": None if code is None else int(code),
        }

    def answer(self, send: bool) -> None:
        if self._run is not None:
            self._run.answer(send is True)

    def stop(self) -> None:
        if self._run is not None:
            self._run.stop()

    def save_debug_log(self) -> Reply:
        if self._run is None or self._busy():
            return {"error": "There is no finished run to save."}
        path = self._ask_save_path(DEBUG_FILE)
        if path is None:
            return {}
        try:
            _write_private(Path(path), self._run.debug.getvalue())
        except OSError as e:
            return {"error": f"Could not save the log: {e.strerror or e}"}
        return {"saved": path}

    def _wait_for_install(self) -> None:
        """Let a cancelled update stop, or finish swapping files, before exiting."""
        self._not_installing.wait(INSTALL_TIMEOUT)

    def _wait_to_join(self) -> bool:
        """After an update, the copy that installed it takes a moment to close."""
        deadline = time.monotonic() + INSTALL_TIMEOUT
        while self._copies is not None and not self._copies.join():
            if time.monotonic() > deadline:
                return False
            time.sleep(0.2)
        return True

    def check_update(self) -> Reply:
        # Checking also deletes what an earlier update left, so never during one.
        if self._updater is None or not self._wait_to_join():
            return {}
        try:
            update = self._updater.check()
        except UpdateError as e:
            return {"error": str(e)}
        if update is None:
            return {}
        return {
            "version": update.version,
            "required": update.required,
            "blocker": self._updater.blocker(),
        }

    def install_update(self) -> Reply:
        """Returns only if the update failed; otherwise the new version opens."""
        with self._lock:
            if self._busy():
                return BUSY
            if self._updater is None or self._updating:
                return {"error": "There is no update to install."}
            try:
                if self._copies is not None and not self._copies.take_over():
                    self._copies.join()
                    return {
                        "error": "Close every other ETH Rescue window first, then "
                        "try again. Updating would stop a rescue running there."
                    }
            except OSError as e:
                return {"error": f"Could not start the update: {e.strerror or e}"}
            self._updating = True
            self._not_installing.clear()
        try:
            version = self._updater.install()
            if self._copies is not None:
                self._copies.record_update(version)
            self._updater.relaunch()
        except (UpdateError, OSError) as e:
            if self._copies is not None:
                self._copies.join()
            self._updating = False
            return {"error": ui.plain(e)}
        finally:
            self._not_installing.set()
        self.quit()
        return {}

    def update_progress(self) -> float:
        return 0.0 if self._updater is None else self._updater.progress

    def quit(self) -> None:
        self._quitting = True
        if self._run is not None:
            self._run.stop()
            self._run.join(QUIT_TIMEOUT)
        self._close_window()
