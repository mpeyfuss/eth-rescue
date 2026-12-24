import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NotRequired, TypedDict

import requests
from eth_account import Account, messages
from eth_account.signers.local import LocalAccount
from hexbytes import HexBytes
from web3 import Web3

from eth_rescue.debug import Trace
from eth_rescue.rpc import RATE_LIMIT_CODES
from eth_rescue.types import (
    BundleEntry,
    CallBundleResult,
    SendBundleResult,
    SimulationResult,
)

SECONDS_PER_BLOCK = 12
MAX_ERROR_LENGTH = 300

# Names must match Flashbots' registry exactly:
# https://github.com/flashbots/dowg/blob/main/builder-registrations.json
BUILDERS = [
    "flashbots",
    "Titan",
    "Eureka",
    "Quasar",
    "Bombora",
    "BTCS",
    "bobthebuilder",
]


class RPCErrorData(TypedDict):
    code: int
    message: str


class RPCResponse[T](TypedDict):
    jsonrpc: str
    id: int
    result: NotRequired[T]
    error: NotRequired[RPCErrorData]


class RelayError(RuntimeError):
    pass


class RelayTimeout(RelayError):
    """The request may or may not have reached the relay."""


class RelayRPCError(RelayError):
    def __init__(self, code: int | None, message: str):
        self.code = code
        super().__init__(message)


class RateLimited(RelayRPCError):
    """Refused before being processed, so the same request can be repeated."""


def _rpc_error(code: int | None, message: str) -> RelayRPCError:
    # MEV Blocker reports rate limits under the generic -32000 code.
    limited = code in RATE_LIMIT_CODES or "rate limit" in message.lower()
    return (RateLimited if limited else RelayRPCError)(code, message[:MAX_ERROR_LENGTH])


def _error_message(response: requests.Response) -> str:
    """Only the relay's JSON-RPC error message: response bodies can echo the
    submitted request, which holds signed transactions."""
    try:
        payload = response.json()
        message = payload["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return ""
    return str(message)[:MAX_ERROR_LENGTH]


def _post(url: str, body: str, headers: dict[str, str], timeout: float) -> Any:
    """Send one JSON-RPC request and return its result. Never retried: the caller
    decides what a request that may have arrived means."""
    try:
        response = requests.post(
            url,
            data=body,
            headers={"Content-Type": "application/json"} | headers,
            timeout=timeout,
        )
    except requests.Timeout as e:
        raise RelayTimeout("Relay request timed out") from e
    except requests.RequestException as e:
        raise RelayError(f"Relay request failed: {type(e).__name__}") from e

    if not response.ok:
        detail = _error_message(response)
        if response.status_code == 429:
            raise RateLimited(429, detail or "HTTP 429")
        suffix = f": {detail}" if detail else ""
        raise RelayError(
            f"Relay request failed with HTTP {response.status_code}{suffix}"
        )

    try:
        payload: RPCResponse[Any] = response.json()
    except ValueError as e:
        raise RelayError("Relay response was not JSON") from e

    if not isinstance(payload, dict):
        raise RelayError("Relay response was not a JSON-RPC object")
    # Some proxies send "error": null beside a result, or a bare string.
    if (error := payload.get("error")) is not None:
        if not isinstance(error, dict):
            raise _rpc_error(None, str(error))
        code = error.get("code")
        raise _rpc_error(
            code if isinstance(code, int) else None, str(error.get("message", ""))
        )

    if "result" not in payload:
        raise RelayError("Relay response did not include a result")
    return payload["result"]


def _traced(
    trace: Trace | None,
    url: str,
    method: str,
    params: list[Any],
    send: Callable[[], Any],
) -> Any:
    if trace is None:
        return send()
    started = time.monotonic()
    outcome: dict[str, Any] = {}
    try:
        outcome["result"] = send()
        return outcome["result"]
    except RelayError as e:
        outcome["error"] = f"{type(e).__name__}: {e}"
        raise
    finally:
        seconds = round(time.monotonic() - started, 3)
        trace(
            "request", url=url, method=method, params=params, seconds=seconds, **outcome
        )


@dataclass(frozen=True)
class PrivateRPC:
    """An RPC that passes single transactions to builders, not the public mempool."""

    label: str
    endpoint_uri: str
    timeout: float = 15.0
    trace: Trace | None = None

    def send_transaction(self, signed_transaction: HexBytes) -> str:
        method = "eth_sendRawTransaction"
        params = [signed_transaction.to_0x_hex()]
        body = json.dumps(
            {"jsonrpc": "2.0", "method": method, "params": params, "id": 1}
        )
        return _traced(
            self.trace,
            self.endpoint_uri,
            method,
            params,
            lambda: _post(self.endpoint_uri, body, {}, self.timeout),
        )


class RelayClient:
    def __init__(
        self,
        w3: Web3,
        signature_account: LocalAccount,
        endpoint_uri: str,
        *,
        builders: list[str] | None = None,
        timeout: float = 15.0,
        trace: Trace | None = None,
    ):
        self.w3 = w3
        self.signature_account = signature_account
        self.endpoint_uri = endpoint_uri
        self.builders = builders
        self.timeout = timeout
        self.trace = trace
        self._request_id = 0

    def _raw_transactions(self, bundle: list[BundleEntry]) -> list[HexBytes]:
        return [HexBytes(entry["signed_transaction"]) for entry in bundle]

    def _request(self, method: str, params: list[dict[str, Any]]) -> Any:
        self._request_id += 1
        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params,
                "id": self._request_id,
            },
            separators=(",", ":"),
        )
        digest = Web3.keccak(text=body).to_0x_hex()
        signed = Account.sign_message(
            messages.encode_defunct(text=digest),
            private_key=self.signature_account.key,
        )

        headers = {
            "X-Flashbots-Signature": f"{self.signature_account.address}:{signed.signature.to_0x_hex()}"  # fmt: skip
        }
        return _traced(
            self.trace,
            self.endpoint_uri,
            method,
            params,
            lambda: _post(self.endpoint_uri, body, headers, self.timeout),
        )

    def simulate(
        self, bundle: list[BundleEntry], block_tag: int | str | None = None
    ) -> SimulationResult:
        latest_block = self.w3.eth.block_number
        block_number = (
            latest_block
            if block_tag is None or block_tag == "latest"
            else int(block_tag)
        )

        if block_number < latest_block:
            raise ValueError("Simulation target block cannot be in the past")

        timestamp = (
            int(self.w3.eth.get_block(latest_block)["timestamp"])
            + (block_number - latest_block) * SECONDS_PER_BLOCK
        )

        raw_transactions = self._raw_transactions(bundle)
        result: CallBundleResult = self._request(
            "eth_callBundle",
            [
                {
                    "txs": [tx.to_0x_hex() for tx in raw_transactions],
                    "blockNumber": hex(block_number),
                    "stateBlockNumber": "latest",
                    "timestamp": timestamp,
                }
            ],
        )

        tx_results = result.get("results")
        if not isinstance(tx_results, list):
            raise RelayError(
                "Relay simulation response did not include transaction results"
            )
        simulation: SimulationResult = {
            "bundleHash": result.get("bundleHash", ""),
            "results": tx_results,
            "totalGasUsed": sum(int(tx.get("gasUsed", 0)) for tx in tx_results),
        }

        return simulation

    def send_bundle(self, bundle: list[BundleEntry], target_block_number: int) -> str:
        """Submit the bundle for one block; returns the relay's bundle hash."""
        raw_transactions = self._raw_transactions(bundle)
        params = {
            "txs": [tx.to_0x_hex() for tx in raw_transactions],
            "blockNumber": hex(target_block_number),
        }
        if self.builders is not None:
            params["builders"] = self.builders
        result: SendBundleResult = self._request("eth_sendBundle", [params])
        return result["bundleHash"]


class RelayWeb3(Web3):
    relay: RelayClient
