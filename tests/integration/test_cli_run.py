import json

import pytest

from eth_rescue import cli, session
from eth_rescue.contract import runtime_codehash
from eth_rescue.bundle import BUNDLE_BLOCK_RANGE
from eth_rescue.engine import ExitCode, RescueContext
from eth_rescue.networks import connect

pytestmark = pytest.mark.integration


@pytest.fixture
def anvil_network(anvil_w3, rescue_contract, relay, monkeypatch):
    """Point the CLI's mainnet entry at Anvil: its chain, its EthRescue and the
    block-building relay double. Blocks advance only when the engine sleeps."""
    code = bytes(anvil_w3.eth.get_code(rescue_contract.address))
    network = session.NETWORKS["mainnet"] | {
        "eth_rescue": rescue_contract.address,
        "eth_rescue_codehash": runtime_codehash(code),
        "chain_id": anvil_w3.eth.chain_id,
    }
    monkeypatch.setitem(session.NETWORKS, "mainnet", network)

    def connect_to_anvil(network, auth, rpc=None, trace=None):
        w3 = connect(network, auth, rpc=rpc, trace=trace)
        w3.relay = relay
        return w3

    monkeypatch.setattr(session, "connect", connect_to_anvil)
    monkeypatch.setattr(
        session,
        "RescueContext",
        lambda **fields: RescueContext(
            **fields
            | {
                "sleep": lambda seconds: relay.mine_block(),
                "poll_interval": 0,
                "head_poll_interval": 0,
            }
        ),
    )
    return anvil_w3.provider.endpoint_uri


def _type_keys(monkeypatch, *accounts):
    keys = [account.key.to_0x_hex() for account in accounts]
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: keys.pop(0))


def _plan(tmp_path, compromised, gas, destination, asset_contracts):
    path = tmp_path / "plan.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "network": "mainnet",
                "compromised": compromised.address,
                "destination": destination.address,
                "gas_wallet": gas.address,
                "options": {"max_blocks": 10},
                "actions": [
                    {
                        "type": "erc20",
                        "contract": asset_contracts["erc20"].address,
                        "amount": "1000",
                    },
                    {
                        "type": "erc721",
                        "contract": asset_contracts["erc721"].address,
                        "token_id": "1",
                    },
                    {
                        "type": "erc1155",
                        "contract": asset_contracts["erc1155"].address,
                        "token_id": "7",
                        "amount": "25",
                    },
                    {
                        "type": "ownership",
                        "contract": asset_contracts["ownable"].address,
                    },
                ],
            }
        )
    )
    return path


def test_cli_run_yes_rescues_everything(
    anvil_network, rescue_accounts, asset_contracts, monkeypatch, tmp_path, capsys
):
    compromised, gas, destination = rescue_accounts
    _type_keys(monkeypatch, compromised, gas)
    plan = _plan(tmp_path, compromised, gas, destination, asset_contracts)

    code = cli.main(["run", str(plan), "--yes", "--json", "--rpc", anvil_network])

    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert code == ExitCode.OK, events
    [outcomes] = [e["outcomes"] for e in events if e["event"] == "outcomes"]
    assert [o["status"] for o in outcomes] == ["rescued"] * 4
    assert [o["action"] for o in outcomes] == [0, 1, 2, 3]
    assert events[-1]["text"] == "Rescue complete."
    assert asset_contracts["erc721"].functions.ownerOf(1).call() == destination.address
    assert asset_contracts["ownable"].functions.owner().call() == destination.address


def test_cli_debug_file_holds_no_keys_or_signed_transactions(
    anvil_network,
    rescue_accounts,
    asset_contracts,
    relay,
    monkeypatch,
    tmp_path,
):
    compromised, gas, destination = rescue_accounts
    _type_keys(monkeypatch, compromised, gas)
    plan = _plan(tmp_path, compromised, gas, destination, asset_contracts)
    path = tmp_path / "debug.ndjson"
    relay.lands = lambda bundle, block: len(relay.sent) > BUNDLE_BLOCK_RANGE

    code = cli.main(
        ["run", str(plan), "--yes", "--rpc", anvil_network, "--debug-file", str(path)]
    )

    text = path.read_text()
    events = [json.loads(line) for line in text.splitlines()]
    assert code == ExitCode.OK
    missed = [event for event in events if event["event"] == "missed_block"]
    assert missed and all("builder" in event for event in missed)
    for account in (compromised, gas):
        assert bytes(account.key).hex() not in text
    for bundle, _target in relay.sent:
        for entry in bundle:
            assert bytes(entry["signed_transaction"]).hex() not in text


def test_cli_simulate_sends_nothing(
    anvil_network,
    rescue_accounts,
    asset_contracts,
    relay,
    monkeypatch,
    tmp_path,
    capsys,
):
    compromised, gas, destination = rescue_accounts
    _type_keys(monkeypatch, compromised, gas)
    plan = _plan(tmp_path, compromised, gas, destination, asset_contracts)

    code = cli.main(["simulate", str(plan), "--json", "--rpc", anvil_network])

    assert code == ExitCode.OK
    assert relay.simulated and relay.sent == []
    assert asset_contracts["erc721"].functions.ownerOf(1).call() == compromised.address
