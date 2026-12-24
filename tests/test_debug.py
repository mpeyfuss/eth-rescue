import io
import json

from hexbytes import HexBytes

from eth_rescue.debug import DebugLog, DebugReporter, TeeReporter


def _events(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_debug_log_hides_signed_transactions_and_url_keys():
    stream = io.StringIO()
    signed = HexBytes(b"\xab" * 200)
    tx_hash = "0x" + "cd" * 32

    DebugLog(stream).record(
        "request",
        url="https://user:pass@rpc.example/v2/secret-key",
        params=[{"txs": [signed.to_0x_hex()], "raw": signed}],
        result={"bundleHash": tx_hash},
    )

    text = stream.getvalue()
    assert "abab" not in text
    assert "secret-key" not in text and "pass" not in text
    [event] = _events(stream)
    assert event["result"]["bundleHash"] == tx_hash


def test_debug_log_survives_a_write_error():
    class FullDisk(io.StringIO):
        def write(self, text):
            raise OSError("No space left on device")

    DebugLog(FullDisk()).record("start")


def test_tee_reporter_shows_and_records_every_event(reporter):
    stream = io.StringIO()
    tee = TeeReporter(reporter, DebugReporter(DebugLog(stream)))

    tee.message("info", "hello")
    tee.submitting(1, 5)

    assert reporter.messages() == ["hello"]
    assert [event["event"] for event in _events(stream)] == ["message", "submitting"]


def test_debug_log_hides_long_hex_without_a_prefix():
    stream = io.StringIO()

    DebugLog(stream).record("message", text="bad transaction " + "ab" * 100)

    assert "abab" not in stream.getvalue()


def test_debug_log_hides_registered_secrets_everywhere():
    stream = io.StringIO()
    log = DebugLog(stream)
    log.hide("cafe" * 16, "private-key")

    log.record("traceback", lines=["boom 0x" + "CAFE" * 16], nested={"k": "cafe" * 16})

    assert "cafe" not in stream.getvalue().lower()
    assert "[private-key]" in stream.getvalue()
