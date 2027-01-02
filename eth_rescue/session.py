"""Everything between a user interface and the engine, shared by the CLI and the
desktop app: key checks, connecting, the debug log and clean error reporting."""

import platform
import time
import traceback
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from decimal import Decimal
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Literal, TextIO
from urllib.parse import urlsplit

from eth_account import Account
from eth_account.signers.local import LocalAccount

from eth_rescue import engine
from eth_rescue.bundle import DEFAULT_GAS_MULTIPLIER
from eth_rescue.debug import DebugLog, DebugReporter, TeeReporter
from eth_rescue.engine import Confirm, ExitCode, RescueContext
from eth_rescue.networks import NETWORKS, PRIVATE_RPCS, connect
from eth_rescue.plan import Plan, PlanError, expand
from eth_rescue.report import Reporter

FLASHBOTS = "flashbots"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

type Command = Literal["simulate", "run"]
type Accounts = tuple[LocalAccount, LocalAccount]


class SessionError(Exception):
    pass


@dataclass(frozen=True)
class RescueOptions:
    rpc: str | None = None
    submit_via: str = FLASHBOTS
    gas_multiplier: Decimal = DEFAULT_GAS_MULTIPLIER
    funding_timeout: float = engine.DEFAULT_FUNDING_TIMEOUT


@dataclass(frozen=True)
class Frontend:
    """How a user interface shows a rescue and answers its questions.
    `read_accounts` returns the compromised and gas wallets, in that order.
    KeyboardInterrupt raised from `sleep`, `check_stop` or the reporter stops the
    rescue."""

    reporter: Reporter
    read_accounts: Callable[[Plan], Accounts]
    confirm: Confirm
    sleep: Callable[[float], None] = time.sleep
    check_stop: Callable[[], None] = lambda: None


def app_version() -> str:
    try:
        return version("eth-rescue")
    except PackageNotFoundError:
        return "unknown"


def _account(label: str, key: str) -> LocalAccount:
    try:
        return Account.from_key(key.strip())
    except ValueError as e:
        raise SessionError(f"{label} private key is not valid") from e


def compromised_account(plan: Plan, key: str) -> LocalAccount:
    account = _account("Compromised wallet", key)
    if account.address != plan.compromised:
        raise SessionError(
            f"That key is for {account.address}, "
            f"but the plan's compromised wallet is {plan.compromised}"
        )
    return account


def gas_account(plan: Plan, key: str) -> LocalAccount:
    account = _account("Gas wallet", key)
    if plan.gas_wallet is not None and account.address != plan.gas_wallet:
        raise SessionError(
            f"That key is for {account.address}, "
            f"but the plan's gas wallet is {plan.gas_wallet}"
        )
    if account.address in (plan.compromised, plan.destination):
        raise SessionError(
            "The gas wallet must differ from the compromised and destination wallets"
        )
    return account


def check_rpc_url(url: str, reporter: Reporter) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SessionError("The RPC URL must be an http(s) URL")
    if parts.scheme == "http" and parts.hostname not in LOCAL_HOSTS:
        reporter.message(
            "warning",
            "The RPC URL is plain http: anyone on the network path can read and "
            "alter its answers. Prefer https.",
        )


def _context(
    load: Callable[[], Plan],
    options: RescueOptions,
    frontend: Frontend,
    log: DebugLog | None,
) -> tuple[Plan, RescueContext]:
    reporter = frontend.reporter
    trace = log.record if log is not None else None
    plan = load()
    if trace is not None:
        trace("plan_file", plan=plan.model_dump(mode="json"))
    private_rpc = PRIVATE_RPCS.get(options.submit_via)
    if private_rpc is not None and plan.options.legacy_fallback:
        raise SessionError(
            f"{private_rpc.label} cannot run the legacy fallback, which needs a "
            "Flashbots bundle. Turn it off in the plan (options.legacy_fallback: false)."
        )
    if private_rpc is not None:
        private_rpc = replace(private_rpc, trace=trace)
    network = NETWORKS[plan.network]
    if network["eth_rescue"] is None or network["eth_rescue_codehash"] is None:
        raise SessionError(f"EthRescue is not deployed on {network['label']} yet")
    if options.rpc:
        check_rpc_url(options.rpc, reporter)
    # A throwaway relay identity: Flashbots reputation is not worth linking runs.
    w3 = connect(network, Account.create(), rpc=options.rpc or None, trace=trace)
    reporter.message("info", f"Connected to {network['label']}.")
    compromised, gas = frontend.read_accounts(plan)
    if log is not None:
        for account in (compromised, gas):
            log.hide(bytes(account.key).hex(), "private-key")
    return plan, RescueContext(
        w3=w3,
        compromised=compromised,
        gas=gas,
        destination=plan.destination,
        reporter=reporter,
        rescue_contract=network["eth_rescue"],
        rescue_codehash=network["eth_rescue_codehash"],
        network=network["label"],
        extra_priority_fee_gwei=Decimal(plan.options.priority_fee_gwei),
        gas_multiplier=options.gas_multiplier,
        max_blocks=plan.options.max_blocks,
        funding_timeout=options.funding_timeout,
        private_rpc=private_rpc,
        trace=trace,
        sleep=frontend.sleep,
        check_stop=frontend.check_stop,
    )


def _after_stop(reporter: Reporter, ctx: RescueContext) -> None:
    if not ctx.progress.sent:
        reporter.message("warning", "Nothing was sent.")
        return
    reporter.message(
        "warning",
        "A bundle was already submitted and may still be included. Check the gas "
        f"wallet {ctx.gas.address} on a block explorer before running again.",
    )


def _execute(
    command: Command,
    load: Callable[[], Plan],
    options: RescueOptions,
    frontend: Frontend,
    log: DebugLog | None,
) -> ExitCode:
    reporter = frontend.reporter
    try:
        plan, ctx = _context(load, options, frontend, log)
    except (PlanError, SessionError, ConnectionError) as e:
        reporter.message("error", str(e))
        return ExitCode.INVALID
    except Exception as e:  # HTTP and RPC errors from the provider
        reporter.message("error", f"Could not reach the network: {e}")
        return ExitCode.INVALID

    rescue_data = expand(plan)
    try:
        if command == "simulate":
            return engine.simulate(ctx, rescue_data, plan.options.legacy_fallback)
        return engine.run(
            ctx,
            rescue_data,
            confirm=frontend.confirm,
            legacy_fallback=plan.options.legacy_fallback,
        )
    except KeyboardInterrupt:
        reporter.message("warning", "Interrupted.")
        _after_stop(reporter, ctx)
        return ExitCode.INTERRUPTED
    except Exception as e:
        if log is not None:
            log.record("traceback", lines=traceback.format_exc().splitlines())
        reporter.message("error", f"Stopped by an unexpected error: {e}")
        _after_stop(reporter, ctx)
        return ExitCode.NOT_INCLUDED if ctx.progress.sent else ExitCode.INVALID


def _start_log(stream: TextIO, command: Command, options: RescueOptions) -> DebugLog:
    log = DebugLog(stream)
    log.hide(str(Path.home()), "home")
    if options.rpc:  # some providers put the API key in the hostname
        with suppress(ValueError):  # a malformed URL is reported later
            log.hide(urlsplit(options.rpc).hostname, "rpc-host")
    log.record(
        "start",
        version=app_version(),
        python=platform.python_version(),
        platform=platform.platform(),
        command=command,
        submit_via=options.submit_via,
        rpc="custom" if options.rpc else "default",
        gas_multiplier=options.gas_multiplier,
        funding_timeout=options.funding_timeout,
    )
    return log


def rescue(
    command: Command,
    load: Callable[[], Plan],
    options: RescueOptions,
    frontend: Frontend,
    debug: TextIO | None = None,
) -> ExitCode:
    """Simulate or run a plan. Problems are reported, not raised. `debug`
    receives a detailed log without keys or signed transactions."""
    if debug is None:
        return _execute(command, load, options, frontend, None)
    log = _start_log(debug, command, options)
    teed = replace(
        frontend, reporter=TeeReporter(frontend.reporter, DebugReporter(log))
    )
    code = _execute(command, load, options, teed, log)
    log.record("exit", code=int(code))
    return code
