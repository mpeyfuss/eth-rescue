import gc
import json
import weakref
from threading import Event

import pytest
from eth_account import Account
from eth_utils import to_hex

from eth_rescue import engine, session
from eth_rescue.desktop.bridge import Bridge
from eth_rescue.desktop.copies import OpenCopies
from eth_rescue.engine import ExitCode
from eth_rescue.types import PreparedBundle

COMPROMISED, GAS, OTHER = (Account.create() for _ in range(3))
DESTINATION = Account.create().address
WAIT = 5


def _plan(**overrides) -> str:
    plan = {
        "version": 1,
        "network": "mainnet",
        "compromised": COMPROMISED.address,
        "destination": DESTINATION,
        "gas_wallet": GAS.address,
        "actions": [{"type": "erc20", "contract": "0x" + "11" * 20, "amount": "5"}],
    }
    return json.dumps(plan | overrides)


def _key(account) -> str:
    return to_hex(account.key)


@pytest.fixture
def window():
    return {"save_path": None, "closed": Event()}


@pytest.fixture
def bridge(window, monkeypatch):
    monkeypatch.setattr(session, "connect", lambda *a, **k: object())
    bridge = Bridge(lambda filename: window["save_path"], window["closed"].set)
    yield bridge
    bridge.stop()


@pytest.fixture
def ready(bridge):
    assert "plan" in bridge.load_plan(_plan())
    assert bridge.enter_keys(_key(COMPROMISED), _key(GAS)) == {
        "gas_wallet": GAS.address
    }
    return bridge


def _engine(monkeypatch, run):
    def wrapped(ctx, rescue_data, *, confirm, legacy_fallback):
        return run(ctx, confirm)

    monkeypatch.setattr(session.engine, "run", wrapped)


def _asking(bridge):
    for _ in range(WAIT * 100):
        if bridge.poll(0)["awaiting_answer"]:
            return
        Event().wait(0.01)
    pytest.fail("never asked")


def _finish(bridge):
    bridge._run.join(WAIT)
    state = bridge.poll(0)
    assert state["code"] is not None
    return state


def _texts(state):
    return [e["text"] for e in state["events"] if e["event"] == "message"]


def test_load_plan_summarizes_what_will_run(bridge):
    plan = bridge.load_plan(_plan())["plan"]

    assert plan["destination"] == DESTINATION
    assert len(plan["actions"]) == 1
    assert json.dumps(plan)


def test_invalid_plan_is_an_error_and_keeps_the_earlier_one(ready):
    assert "destination" in ready.load_plan(_plan(destination="0x1"))["error"]
    assert ready._accounts is not None


def test_loading_a_plan_forgets_the_keys(ready):
    ready.load_plan(_plan())

    assert "both keys" in ready.start("run", "", "flashbots")["error"]


def test_wrong_keys_are_reported_per_field_without_the_key(bridge):
    bridge.load_plan(_plan())

    reply = bridge.enter_keys(_key(OTHER), "0xnot-a-key")

    assert set(reply["errors"]) == {"compromised", "gas"}
    assert OTHER.address in reply["errors"]["compromised"]
    assert _key(OTHER)[2:] not in str(reply) and "not-a-key" not in str(reply)
    assert bridge._accounts is None


@pytest.mark.parametrize(
    ("send", "code"), [(True, ExitCode.OK), (False, ExitCode.DECLINED)]
)
def test_run_waits_for_the_answer(ready, monkeypatch, send, code):
    _engine(
        monkeypatch,
        lambda ctx, confirm: ExitCode.OK if confirm() else ExitCode.DECLINED,
    )

    ready.start("run", "", "flashbots")
    _asking(ready)
    assert ready.start("run", "", "flashbots") == {
        "error": "A rescue is still running."
    }
    ready.answer(send)

    assert _finish(ready)["code"] == code


def test_an_answer_before_the_question_is_ignored(ready, monkeypatch):
    asked = Event()

    def run(ctx, confirm):
        asked.wait(WAIT)
        return ExitCode.OK if confirm() else ExitCode.DECLINED

    _engine(monkeypatch, run)
    ready.start("run", "", "flashbots")
    ready.answer(True)
    asked.set()

    _asking(ready)
    ready.answer(False)
    assert _finish(ready)["code"] == ExitCode.DECLINED


def test_stop_at_the_question_sends_nothing(ready, monkeypatch):
    _engine(monkeypatch, lambda ctx, confirm: confirm() and pytest.fail("sent"))

    ready.start("run", "", "flashbots")
    _asking(ready)
    ready.stop()

    state = _finish(ready)
    assert state["code"] == ExitCode.INTERRUPTED
    assert _texts(state)[-1] == "Nothing was sent."


def test_stop_while_waiting_after_a_send_says_it_may_still_land(ready, monkeypatch):
    sent = Event()

    def run(ctx, confirm):
        ctx.progress.sent = True
        sent.set()
        ctx.sleep(60)

    _engine(monkeypatch, run)
    ready.start("run", "", "flashbots")
    sent.wait(WAIT)
    ready.stop()

    state = _finish(ready)
    assert state["code"] == ExitCode.INTERRUPTED
    assert "may still be included" in _texts(state)[-1]


def test_stop_takes_effect_at_the_simulation_before_a_send(ready, monkeypatch):
    bundle = PreparedBundle([], 0, 0, 0, 0, 0, 1, 0, 0, 0)

    def run(ctx, confirm):
        ready.stop()
        ctx.reporter.simulation({"results": []}, bundle, False)
        pytest.fail("went on to send")

    _engine(monkeypatch, run)
    ready.start("run", "", "flashbots")

    assert _finish(ready)["code"] == ExitCode.INTERRUPTED


@pytest.mark.parametrize("private", [False, True])
def test_stop_after_the_last_check_of_the_chain_still_prevents_the_send(
    ready, monkeypatch, private
):
    bundle = PreparedBundle([], 0, 0, 0, 0, 0, 1, 0, 0, 0)

    class Route:
        label = "MEV Blocker"

        def send_transaction(self, signed):
            pytest.fail("sent")

    def run(ctx, confirm):
        ready.stop()
        if private:
            engine._submit_privately(ctx, Route(), b"", 1, 5)
        else:
            engine._submit(ctx, bundle, 5)

    _engine(monkeypatch, run)
    ready.start("run", "", "flashbots")

    state = _finish(ready)
    assert state["code"] == ExitCode.INTERRUPTED
    assert _texts(state)[-1] == "Nothing was sent."


def test_stop_while_a_private_send_is_announced_prevents_it(ready, monkeypatch):
    class Route:
        label = "MEV Blocker"

        def send_transaction(self, signed):
            pytest.fail("sent")

    def run(ctx, confirm):
        monkeypatch.setattr(ctx.reporter, "submitting", lambda *a: ready.stop())
        engine._submit_privately(ctx, Route(), b"", 1, 5)

    _engine(monkeypatch, run)
    ready.start("run", "", "flashbots")

    state = _finish(ready)
    assert state["code"] == ExitCode.INTERRUPTED
    assert _texts(state)[-1] == "Nothing was sent."


def test_stop_during_the_first_send_prevents_the_rest(ready, monkeypatch):
    bundle = PreparedBundle([], 0, 0, 0, 0, 0, 1, 0, 0, 0)
    sent = []

    class Chain:
        relay = property(lambda self: self)

        def send_bundle(self, entries, target_block_number):
            sent.append(target_block_number)
            ready.stop()

    monkeypatch.setattr(session, "connect", lambda *a, **k: Chain())
    _engine(monkeypatch, lambda ctx, confirm: engine._submit(ctx, bundle, 5))
    ready.start("run", "", "flashbots")

    state = _finish(ready)
    assert sent == [1]
    assert state["code"] == ExitCode.INTERRUPTED
    assert "may still be included" in _texts(state)[-1]


def test_forgotten_keys_are_gone_after_a_run(ready, monkeypatch):
    _engine(monkeypatch, lambda ctx, confirm: ExitCode.OK)
    held = [weakref.ref(account) for account in ready._accounts]
    ready.start("run", "", "flashbots")
    _finish(ready)

    ready.forget_keys()
    gc.collect()

    assert [account() for account in held] == [None, None]


def test_a_rescue_waits_while_another_copy_installs_an_update(
    ready, monkeypatch, tmp_path
):
    _engine(monkeypatch, lambda ctx, confirm: ExitCode.OK)
    other = OpenCopies(tmp_path / "lock")
    ready._copies = OpenCopies(tmp_path / "lock")

    assert other.take_over()
    assert "update" in ready.start("run", "", "flashbots")["error"]

    other.join()
    assert ready.start("run", "", "flashbots") == {}


def test_a_window_left_over_from_before_an_update_cannot_start_a_rescue(
    ready, tmp_path
):
    ready._copies = OpenCopies(tmp_path / "lock")
    OpenCopies(tmp_path / "lock").record_update("99.0.0")

    assert "updated" in ready.start("run", "", "flashbots")["error"]


def test_close_is_refused_and_announced_only_while_running(ready, monkeypatch, window):
    _engine(monkeypatch, lambda ctx, confirm: ctx.sleep(60))
    assert ready._allow_close()

    ready.start("run", "", "flashbots")
    assert not ready._allow_close()
    assert ready.poll(0)["close_requested"]
    assert not ready.poll(0)["close_requested"]

    ready.quit()
    assert window["closed"].is_set()
    assert ready._allow_close()


def test_debug_log_is_saved_privately_without_keys(
    ready, monkeypatch, window, tmp_path
):
    def run(ctx, confirm):
        raise RuntimeError(f"{_key(COMPROMISED)} {_key(GAS)[2:]}")

    _engine(monkeypatch, run)
    ready.start("run", "https://rpc.example/v2/SECRET", "flashbots")
    _finish(ready)
    assert ready.save_debug_log() == {}

    path = tmp_path / "log.ndjson"
    path.touch(0o644)
    window["save_path"] = str(path)
    assert ready.save_debug_log() == {"saved": str(path)}

    text = path.read_text()
    assert path.stat().st_mode & 0o777 == 0o600
    assert "traceback" in text
    for secret in (_key(COMPROMISED)[2:], _key(GAS)[2:], "SECRET"):
        assert secret not in text


def test_only_intended_methods_are_exposed_to_the_page(bridge):
    assert {name for name in dir(bridge) if not name.startswith("_")} == {
        "answer",
        "check_update",
        "enter_keys",
        "forget_keys",
        "info",
        "install_update",
        "load_plan",
        "new_gas_wallet",
        "poll",
        "quit",
        "save_debug_log",
        "start",
        "stop",
        "update_progress",
    }
