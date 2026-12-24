"""The --debug-file log: everything needed to see why a rescue did not land, and
nothing that could be used to replay it."""

import json
import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any, TextIO

from eth_rescue import ui
from eth_rescue.report import JsonReporter, Reporter

type Trace = Callable[..., None]


# `ui.plain` only hides 0x-prefixed blobs; some libraries print hex without it.
BARE_HEX_RE = re.compile(r"(?<![0-9a-fA-FxX])[0-9a-fA-F]{130,}")


class DebugLog:
    """Newline-delimited JSON, flushed per event so a crash loses nothing."""

    def __init__(self, stream: TextIO):
        self.stream = stream
        self._hidden: list[tuple[re.Pattern[str], str]] = []

    def hide(self, secret: str | None, label: str) -> None:
        """Replace every later occurrence of `secret`, whatever its case."""
        if secret:
            self._hidden.append((re.compile(re.escape(secret), re.I), f"[{label}]"))

    def record(self, event: str, **fields: Any) -> None:
        time = datetime.now(UTC).isoformat(timespec="milliseconds")
        line = json.dumps({"time": time, "event": event} | self._clean(fields))
        try:
            self.stream.write(line + "\n")
            self.stream.flush()
        except OSError:  # a full disk must not stop a rescue
            pass

    def _text(self, value: Any) -> str:
        text = str(value)
        for pattern, label in self._hidden:
            text = pattern.sub(label, text)
        return ui.plain(BARE_HEX_RE.sub("[hex hidden]", text))

    def _clean(self, value: Any) -> Any:
        """JSON-ready copy whose strings hold no secrets, signed transactions,
        signatures or API keys in URLs."""
        if value is None or isinstance(value, bool | int | float):
            return value
        if isinstance(value, Mapping):
            return {self._text(key): self._clean(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self._clean(item) for item in value]
        if isinstance(value, bytes):
            return self._text(f"0x{value.hex()}")
        return self._text(value)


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
