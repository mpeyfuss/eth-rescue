"""The --debug-file log: everything needed to see why a rescue did not land, and
nothing that could be used to replay it."""

import json
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any, TextIO

from eth_rescue import ui
from eth_rescue.report import JsonReporter, Reporter

type Trace = Callable[..., None]


def _clean(value: Any) -> Any:
    """JSON-ready copy whose strings went through `ui.plain`, which hides signed
    transactions, signatures and API keys in URLs."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, Mapping):
        return {ui.plain(key): _clean(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_clean(item) for item in value]
    if isinstance(value, bytes):
        return ui.plain(f"0x{value.hex()}")
    return ui.plain(value)


class DebugLog:
    """Newline-delimited JSON, flushed per event so a crash loses nothing."""

    def __init__(self, stream: TextIO):
        self.stream = stream

    def record(self, event: str, **fields: Any) -> None:
        time = datetime.now(UTC).isoformat(timespec="milliseconds")
        line = json.dumps({"time": time, "event": event} | _clean(fields))
        try:
            self.stream.write(line + "\n")
            self.stream.flush()
        except OSError:  # a full disk must not stop a rescue
            pass


class DebugReporter(JsonReporter):
    def __init__(self, log: DebugLog):
        self.log = log

    def _emit(self, event: str, **fields: Any) -> None:
        self.log.record(event, **fields)


class TeeReporter:
    """Shows every event through `shown` and copies it to `copy`."""

    def __init__(self, shown: Reporter, copy: Reporter):
        self._shown = shown
        self._copy = copy

    def waiting(self, text: str) -> AbstractContextManager[Any]:
        return self._shown.waiting(text)

    def __getattr__(self, name: str) -> Callable[..., None]:
        copy, show = getattr(self._copy, name), getattr(self._shown, name)

        def both(*args: Any, **options: Any) -> None:
            copy(*args, **options)
            show(*args, **options)

        return both
