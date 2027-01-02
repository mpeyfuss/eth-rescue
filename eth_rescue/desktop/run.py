"""One simulate or run on its own thread. The page polls `events`; the engine's
questions wait for `answer`, and `stop` is the desktop's Ctrl-C."""

import io
import re
from collections.abc import Callable
from threading import Event, Thread
from typing import Any

from eth_rescue import ui
from eth_rescue.engine import ExitCode
from eth_rescue.plan import Plan
from eth_rescue.report import JsonReporter, Level
from eth_rescue.session import Accounts, Command, Frontend, RescueOptions, rescue
from eth_rescue.types import PreparedBundle, SimulationResult


class DesktopReporter(JsonReporter):
    def __init__(self, events: list[dict[str, Any]], check_stop: Callable[[], None]):
        self._events = events
        self._check_stop = check_stop

    def _emit(self, event: str, **fields: Any) -> None:
        self._events.append({"event": event, **fields})

    def message(self, level: Level, text: str) -> None:
        # Some messages are padded into columns for a terminal.
        super().message(level, re.sub(" {2,}", " ", text))

    def funding(self, address: str, required: int, balance: int) -> None:
        self._emit(
            "funding",
            address=address,
            funded=balance >= required,
            balance=ui.ether(balance),
            required=ui.ether(required, round_up=True),
            missing=ui.ether(max(0, required - balance), round_up=True),
        )

    def simulation(
        self, result: SimulationResult, bundle: PreparedBundle, recheck: bool
    ) -> None:
        self._check_stop()
        self._emit(
            "simulation",
            ok=not any(ui.simulation_errors(result)),
            target_block=bundle.target_block,
            recheck=recheck,
        )

    def submitting(self, first_block: int, last_block: int) -> None:
        # The engine reports this right before it sends, so a stop that arrived
        # while the network was busy still prevents the send.
        self._check_stop()
        super().submitting(first_block, last_block)

    def final_state(self, compromised_balance: int, delegation: str | None) -> None:
        self._emit(
            "final_state",
            compromised_balance=ui.ether(compromised_balance),
            compromised_delegation=delegation,
        )


class RescueRun:
    def __init__(
        self, command: Command, plan: Plan, accounts: Accounts, options: RescueOptions
    ):
        self.command = command
        self.events: list[dict[str, Any]] = []
        self.awaiting_answer = False
        self.code: ExitCode | None = None
        self.debug = io.StringIO()
        self._plan = plan
        self._accounts: Accounts | None = accounts
        self._options = options
        self._stop = Event()
        self._answered = Event()
        self._answer = False
        self._thread = Thread(target=self._work, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def join(self, timeout: float | None = None) -> None:
        self._thread.join(timeout)

    @property
    def running(self) -> bool:
        return self.code is None

    @property
    def stopping(self) -> bool:
        return self.running and self._stop.is_set()

    def answer(self, send: bool) -> None:
        if self.awaiting_answer and not self._answered.is_set():
            self._answer = send
            self._answered.set()

    def stop(self) -> None:
        self._stop.set()
        self._answered.set()

    def _check_stop(self) -> None:
        if self._stop.is_set():
            raise KeyboardInterrupt

    def _sleep(self, seconds: float) -> None:
        self._stop.wait(seconds)
        self._check_stop()

    def _confirm(self) -> bool:
        self.awaiting_answer = True
        self._answered.wait()
        self.awaiting_answer = False
        self._check_stop()
        return self._answer

    def _work(self) -> None:
        reporter = DesktopReporter(self.events, self._check_stop)
        code = ExitCode.NOT_INCLUDED
        try:
            code = rescue(
                self.command,
                lambda: self._plan,
                self._options,
                Frontend(
                    reporter=reporter,
                    read_accounts=lambda plan: self._accounts,
                    confirm=self._confirm,
                    sleep=self._sleep,
                ),
                debug=self.debug,
            )
        except BaseException as e:  # the page must always learn that it ended
            reporter.message(
                "error",
                f"Stopped by an unexpected error: {e}. Check the gas wallet on a "
                "block explorer before running again.",
            )
        finally:
            self._accounts = None  # the page can look at a finished run for hours
            self.code = code
