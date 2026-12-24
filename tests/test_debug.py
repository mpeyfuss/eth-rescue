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
