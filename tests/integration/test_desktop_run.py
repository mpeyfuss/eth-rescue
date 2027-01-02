import json
import time

import pytest
from eth_utils import to_hex

from eth_rescue import session
from eth_rescue.contract import runtime_codehash
from eth_rescue.desktop.bridge import Bridge
from eth_rescue.engine import ExitCode, RescueContext
from eth_rescue.networks import connect

pytestmark = pytest.mark.integration


def test_desktop_simulates_then_rescues_after_the_answer(
    anvil_w3, rescue_contract, relay, rescue_accounts, asset_contracts, monkeypatch
):
    compromised, gas, destination = rescue_accounts
    code = bytes(anvil_w3.eth.get_code(rescue_contract.address))
    monkeypatch.setitem(
        session.NETWORKS,
        "mainnet",
        session.NETWORKS["mainnet"]
        | {
            "eth_rescue": rescue_contract.address,
            "eth_rescue_codehash": runtime_codehash(code),
            "chain_id": anvil_w3.eth.chain_id,
        },
    )

    def connect_to_anvil(*args, **kwargs):
        w3 = connect(*args, **kwargs)
        w3.relay = relay
        return w3

    def context(**fields):
        stoppable = fields["sleep"]

        def sleep(seconds):
            stoppable(0)
            relay.mine_block()

        instant = {"sleep": sleep, "poll_interval": 0, "head_poll_interval": 0}
        return RescueContext(**fields | instant)

    monkeypatch.setattr(session, "connect", connect_to_anvil)
    monkeypatch.setattr(session, "RescueContext", context)

    plan = {
        "version": 1,
        "network": "mainnet",
        "compromised": compromised.address,
        "destination": destination.address,
        "gas_wallet": gas.address,
        "actions": [
            {
                "type": "erc721",
                "contract": asset_contracts["erc721"].address,
                "token_id": "1",
            }
        ],
    }
    bridge = Bridge(lambda filename: None, lambda: None)
    assert "plan" in bridge.load_plan(json.dumps(plan))
    bridge.enter_keys(to_hex(compromised.key), to_hex(gas.key))
    rpc = anvil_w3.provider.endpoint_uri

    bridge.start("simulate", rpc, "flashbots")
    bridge._run.join(60)
    assert bridge.poll(0)["code"] == ExitCode.OK, bridge.poll(0)
    assert relay.sent == []

    bridge.start("run", rpc, "flashbots")
    deadline = time.monotonic() + 60
    while not bridge.poll(0)["awaiting_answer"]:
        assert time.monotonic() < deadline, bridge.poll(0)
        time.sleep(0.05)
    assert relay.sent == []
    bridge.answer(True)
    bridge._run.join(60)

    state = bridge.poll(0)
    assert state["code"] == ExitCode.OK, state
    assert json.dumps(state)
    assert asset_contracts["erc721"].functions.ownerOf(1).call() == destination.address
