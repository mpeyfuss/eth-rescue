import json
from types import SimpleNamespace

import pytest
import requests
from eth_account import Account, messages
from hexbytes import HexBytes
from web3 import Web3

from eth_rescue.relay import (
    MAX_ERROR_LENGTH,
    PrivateRPC,
    RateLimited,
    RelayClient,
    RelayError,
    RelayRPCError,
    RelayTimeout,
)


class Response:
    ok = True
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def _client():
    eth = SimpleNamespace(
        block_number=100,
        get_block=lambda number: {"timestamp": 1_000},
    )
    w3 = SimpleNamespace(
        eth=eth,
        keccak=lambda value: HexBytes(b"\x11" * 32),
    )
    return RelayClient(w3, Account.create(), "https://relay.example")


def test_send_bundle_signs_exact_json_rpc_body(monkeypatch):
    requests = []
    response = {"jsonrpc": "2.0", "id": 1, "result": {"bundleHash": "0xabc"}}
    monkeypatch.setattr(
        "eth_rescue.relay.requests.post",
        lambda url, **kwargs: requests.append((url, kwargs)) or Response(response),
    )
    signer = Account.create()
    client = RelayClient(
        SimpleNamespace(), signer, "https://relay.example", builders=["builder"]
    )

    bundle_hash = client.send_bundle(
        [{"signed_transaction": HexBytes("0x1234")}], target_block_number=42
    )

    url, request = requests[0]
    body = json.loads(request["data"])
    assert url == "https://relay.example"
    assert request["timeout"] == 15.0
    assert body["method"] == "eth_sendBundle"
    assert body["params"] == [
        {"txs": ["0x1234"], "blockNumber": "0x2a", "builders": ["builder"]}
    ]
    assert request["headers"]["X-Flashbots-Signature"].startswith(f"{signer.address}:")
    address, signature = request["headers"]["X-Flashbots-Signature"].split(":")
    digest = Web3.keccak(text=request["data"]).to_0x_hex()
    assert digest.startswith("0x")
    assert signature.startswith("0x")
    recovered = Account.recover_message(
        messages.encode_defunct(text=digest), signature=signature
    )
    assert address == recovered == signer.address
    assert bundle_hash == "0xabc"


def test_send_bundle_omits_builders_when_not_configured(monkeypatch):
    request_params = []
    client = _client()
    monkeypatch.setattr(
        client,
        "_request",
        lambda method, params: request_params.extend(params) or {"bundleHash": "0xabc"},
    )

    client.send_bundle(
        [{"signed_transaction": HexBytes("0x1234")}], target_block_number=42
    )

    assert request_params == [{"txs": ["0x1234"], "blockNumber": "0x2a"}]


def test_simulate_builds_expected_call_bundle_request(monkeypatch):
    client = _client()
    calls = []
    monkeypatch.setattr(
        client,
        "_request",
        lambda method, params: (
            calls.append((method, params))
            or {
                "bundleHash": "0xbundle",
                "results": [{"txHash": "0xtx", "gasUsed": 21_000}, {"gasUsed": 30_000}],
            }
        ),
    )

    result = client.simulate(
        [
            {"signed_transaction": HexBytes("0x1234")},
            {"signed_transaction": HexBytes("0xabcd")},
        ],
        block_tag=103,
    )

    assert calls == [
        (
            "eth_callBundle",
            [
                {
                    "txs": ["0x1234", "0xabcd"],
                    "blockNumber": "0x67",
                    "stateBlockNumber": "latest",
                    "timestamp": 1_036,
                }
            ],
        )
    ]
    assert result["bundleHash"] == "0xbundle"
    assert result["totalGasUsed"] == 51_000


def test_simulate_rejects_past_target_block():
    client = _client()

    with pytest.raises(ValueError, match="cannot be in the past"):
        client.simulate([], block_tag=99)


def test_simulate_rejects_missing_transaction_results(monkeypatch):
    client = _client()
    monkeypatch.setattr(client, "_request", lambda method, params: {})

    with pytest.raises(RelayError, match="transaction results"):
        client.simulate([], block_tag=100)


def test_request_reports_transport_errors_by_type_only(monkeypatch):
    client = _client()

    def raise_transport(*args, **kwargs):
        raise requests.ConnectionError("https://user:secret@relay.example offline")

    monkeypatch.setattr("eth_rescue.relay.requests.post", raise_transport)
    with pytest.raises(RelayError) as error:
        client._request("eth_test", [{}])

    assert str(error.value) == "Relay request failed: ConnectionError"


def test_request_reports_timeouts_distinctly(monkeypatch):
    client = _client()

    def time_out(*args, **kwargs):
        raise requests.Timeout("slow")

    monkeypatch.setattr("eth_rescue.relay.requests.post", time_out)
    with pytest.raises(RelayTimeout):
        client._request("eth_test", [{}])


def test_request_rejects_non_json_response(monkeypatch):
    client = _client()

    class InvalidJSONResponse(Response):
        def json(self):
            raise ValueError("invalid json")

    monkeypatch.setattr(
        "eth_rescue.relay.requests.post",
        lambda *args, **kwargs: InvalidJSONResponse({}),
    )
    with pytest.raises(RelayError, match="was not JSON"):
        client._request("eth_test", [{}])


def _http_error(status, body):
    response = requests.Response()
    response.status_code = status
    response.url = "https://relay.example"
    response._content = body
    return response


def test_http_error_never_echoes_the_response_body(monkeypatch):
    client = _client()
    signed = "0x02" + "ab" * 200
    body = json.dumps({"request": {"params": [{"txs": [signed]}]}}).encode()
    monkeypatch.setattr(
        "eth_rescue.relay.requests.post",
        lambda *args, **kwargs: _http_error(400, body),
    )

    with pytest.raises(RelayError) as error:
        client._request("eth_test", [{}])

    assert str(error.value) == "Relay request failed with HTTP 400"


def test_http_error_includes_bounded_json_rpc_message(monkeypatch):
    client = _client()
    body = json.dumps({"error": {"code": -1, "message": "blocked " * 100}}).encode()
    monkeypatch.setattr(
        "eth_rescue.relay.requests.post",
        lambda *args, **kwargs: _http_error(403, body),
    )

    with pytest.raises(RelayError, match=r"HTTP 403: blocked") as error:
        client._request("eth_test", [{}])

    assert len(str(error.value)) < MAX_ERROR_LENGTH + 50


def test_request_raises_typed_rpc_error(monkeypatch):
    client = _client()
    monkeypatch.setattr(
        "eth_rescue.relay.requests.post",
        lambda *args, **kwargs: Response(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "error": {"code": -32000, "message": "bad bundle"},
            }
        ),
    )

    with pytest.raises(RelayRPCError, match="bad bundle") as error:
        client._request("eth_test", [{}])

    assert error.value.code == -32000


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"jsonrpc": "2.0", "id": 1, "error": None, "result": "ok"}, "ok"),
        ({"jsonrpc": "2.0", "id": 1, "error": "rate limited"}, RelayRPCError),
        (["not", "an", "object"], RelayError),
    ],
    ids=["null-error", "string-error", "array"],
)
def test_request_tolerates_odd_json_rpc_shapes(monkeypatch, payload, expected):
    client = _client()
    monkeypatch.setattr(
        "eth_rescue.relay.requests.post", lambda *args, **kwargs: Response(payload)
    )

    if isinstance(expected, type):
        with pytest.raises(expected):
            client._request("eth_test", [{}])
    else:
        assert client._request("eth_test", [{}]) == expected


def test_request_rejects_response_without_result(monkeypatch):
    client = _client()
    monkeypatch.setattr(
        "eth_rescue.relay.requests.post",
        lambda *args, **kwargs: Response({"jsonrpc": "2.0", "id": 1}),
    )

    with pytest.raises(RelayError, match="did not include a result"):
        client._request("eth_test", [{}])


def test_private_rpc_sends_the_raw_transaction_once(monkeypatch):
    requests = []
    monkeypatch.setattr(
        "eth_rescue.relay.requests.post",
        lambda url, **kwargs: (
            requests.append((url, kwargs))
            or Response({"jsonrpc": "2.0", "id": 1, "result": "0xhash"})
        ),
    )

    result = PrivateRPC("Private", "https://private.example").send_transaction(
        HexBytes("0x1234")
    )

    [(url, request)] = requests
    body = json.loads(request["data"])
    assert result == "0xhash"
    assert url == "https://private.example"
    assert (body["method"], body["params"]) == ("eth_sendRawTransaction", ["0x1234"])


def test_requests_are_traced_with_their_outcome(monkeypatch):
    responses = [
        Response({"jsonrpc": "2.0", "id": 1, "result": "0xhash"}),
        Response({"jsonrpc": "2.0", "id": 1, "error": {"code": 1, "message": "no"}}),
    ]
    monkeypatch.setattr(
        "eth_rescue.relay.requests.post", lambda *args, **kwargs: responses.pop(0)
    )
    traced = []
    rpc = PrivateRPC(
        "Private",
        "https://private.example",
        trace=lambda event, **fields: traced.append(fields),
    )

    rpc.send_transaction(HexBytes("0x1234"))
    with pytest.raises(RelayRPCError):
        rpc.send_transaction(HexBytes("0x1234"))

    assert traced[0]["result"] == "0xhash"
    assert traced[1]["error"] == "RelayRPCError: no"


def test_private_rpc_recognises_mev_blockers_rate_limit(monkeypatch):
    error = {"code": -32000, "message": "Request rate limited"}
    monkeypatch.setattr(
        "eth_rescue.relay.requests.post",
        lambda *args, **kwargs: Response({"jsonrpc": "2.0", "id": 1, "error": error}),
    )

    with pytest.raises(RateLimited):
        PrivateRPC("Private", "https://private.example").send_transaction(
            HexBytes("0x1234")
        )
