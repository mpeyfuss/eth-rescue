import argparse
import getpass
import math
import os
import sys
import textwrap
import warnings
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from typing import NoReturn, TextIO

from eth_account import Account
from eth_utils import to_hex
from rich_argparse import RawDescriptionRichHelpFormatter

from eth_rescue import engine, ui
from eth_rescue.bundle import (
    DEFAULT_GAS_MULTIPLIER,
    MAX_GAS_MULTIPLIER,
    MIN_GAS_MULTIPLIER,
)
from eth_rescue.engine import HIGH_PRIORITY_FEE_GWEI, ExitCode
from eth_rescue.networks import PRIVATE_RPCS
from eth_rescue.plan import Plan, PlanError, expand, load_plan, render_schema
from eth_rescue.report import JsonReporter, Reporter, RichReporter
from eth_rescue.session import (
    FLASHBOTS,
    Accounts,
    Frontend,
    RescueOptions,
    SessionError,
    app_version,
    compromised_account,
    gas_account,
    rescue,
)

RPC_ENV = "ETH_RESCUE_RPC_URL"
GUIDE_URL = "https://github.com/mpeyfuss/eth-rescue#readme"
HELP_WIDTH = 72

KEYS_NOTE = (
    "It asks for the compromised-wallet and gas-wallet private keys at a hidden "
    "prompt; keys are never read from arguments, files or the environment."
)
INVALID_MEANING = (
    "invalid plan, arguments, keys, network or deployment, or an RPC error "
    "before anything was sent"
)
SIMULATE_EXIT_CODES = {
    ExitCode.OK: "the bundle simulates cleanly",
    ExitCode.INVALID: INVALID_MEANING,
    ExitCode.SIMULATION_FAILED: "the simulation failed",
    ExitCode.UNFUNDED: "the gas wallet was not funded in time",
    ExitCode.INTERRUPTED: "interrupted",
}
RUN_EXIT_CODES = {
    ExitCode.OK: "included; every checkable action verified",
    ExitCode.INVALID: INVALID_MEANING,
    ExitCode.SIMULATION_FAILED: "simulation failed; nothing was sent",
    ExitCode.UNFUNDED: "the gas wallet was not funded in time",
    ExitCode.NOT_INCLUDED: (
        "not included within options.max_blocks, or it cannot tell whether a "
        "bundle landed: check the gas wallet on a block explorer before running "
        "again"
    ),
    ExitCode.UNRESCUED: "included, but an action was not rescued",
    ExitCode.DECLINED: "declined at the confirmation",
    ExitCode.INTERRUPTED: (
        "interrupted; the message says whether a bundle was already submitted"
    ),
}


class ArgumentParser(argparse.ArgumentParser):
    """Usage errors exit 1 (invalid input); argparse's own 2 means
    "simulation failed" here."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("formatter_class", RawDescriptionRichHelpFormatter)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(ExitCode.INVALID, f"{self.prog}: error: {message}\n")


def _reporter(args: argparse.Namespace) -> Reporter:
    return JsonReporter() if args.json else RichReporter()


def _validate(args: argparse.Namespace) -> int:
    reporter = _reporter(args)
    try:
        plan = load_plan(args.plan)
    except PlanError as e:
        reporter.message("error", f"Invalid plan {args.plan}:\n{e}")
        return ExitCode.INVALID
    reporter.message("info", f"Network:            {plan.network}")
    reporter.message("info", f"Compromised wallet: {plan.compromised}")
    reporter.message("info", f"Destination wallet: {plan.destination}")
    reporter.message("info", f"Gas wallet:         {plan.gas_wallet or '(not set)'}")
    reporter.message(
        "info", f"Extra priority fee: {plan.options.priority_fee_gwei} gwei"
    )
    if Decimal(plan.options.priority_fee_gwei) > HIGH_PRIORITY_FEE_GWEI:
        reporter.message(
            "warning",
            "options.priority_fee_gwei is unusually high and is paid on every gas "
            "unit; check it for a typo.",
        )
    reporter.plan(expand(plan))
    reporter.message("success", "Plan is valid.")
    return ExitCode.OK


def _schema(_: argparse.Namespace) -> int:
    sys.stdout.write(render_schema())
    return ExitCode.OK


def _create_private_file(path: Path) -> TextIO:
    """A new file only the user can read; never overwrites one."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as e:
        raise SessionError(f"{path} already exists; not overwriting it") from e
    except OSError as e:
        raise SessionError(f"could not create {path}: {e.strerror or e}") from e
    return os.fdopen(fd, "w", encoding="utf-8")


def _write_new_key(path: Path, key: str) -> None:
    with _create_private_file(path) as file:
        file.write(key + "\n")


def _new_gas_wallet(args: argparse.Namespace) -> int:
    account = Account.create()
    key = to_hex(account.key)
    if args.out is not None:
        try:
            _write_new_key(args.out, key)
        except SessionError as e:
            ui.error(str(e))
            return ExitCode.INVALID
    # Plain lines, not a rich panel, so the key never wraps or picks up borders.
    print(f"Address:     {account.address}")
    if args.out is None:
        print(f"Private key: {key}")
        ui.warning(
            "Save the private key now; it is not stored anywhere. Put the address "
            "in your plan as gas_wallet, and keep the key to recover any unused "
            "balance."
        )
    else:
        ui.success(
            f"Private key written to {args.out} (readable only by you). Put the "
            "address in your plan as gas_wallet, and keep the file to recover any "
            "unused balance."
        )
    return ExitCode.OK


def gas_multiplier(value: str) -> Decimal:
    try:
        multiplier = Decimal(value)
    except InvalidOperation as e:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from e
    if not multiplier.is_finite() or not (
        MIN_GAS_MULTIPLIER <= multiplier <= MAX_GAS_MULTIPLIER
    ):
        raise argparse.ArgumentTypeError(
            f"must be between {MIN_GAS_MULTIPLIER} and {MAX_GAS_MULTIPLIER}"
        )
    return multiplier


def funding_timeout(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from e
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("must be a finite number of seconds >= 0")
    return seconds


def _hidden_input(prompt: str) -> str:
    """getpass that refuses to fall back to echoing the key."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning as e:
            raise SessionError(
                "this terminal cannot hide typed input; run in a regular terminal"
            ) from e
        except EOFError as e:
            raise SessionError("no private key was entered") from e


def read_accounts(plan: Plan) -> Accounts:
    if not sys.stdin.isatty():
        raise SessionError(
            "private keys are entered at a hidden prompt; run in a terminal"
        )
    compromised = compromised_account(
        plan, _hidden_input("Compromised wallet private key (hidden): ")
    )
    gas = gas_account(plan, _hidden_input("Gas wallet private key (hidden): "))
    return compromised, gas


def _confirm() -> bool:
    if not sys.stdin.isatty():
        return False
    sys.stderr.write("Send the rescue bundle now? [y/N] ")
    sys.stderr.flush()
    try:
        return input().strip().lower() in {"y", "yes"}
    except (EOFError, KeyboardInterrupt):
        sys.stderr.write("\n")
        return False


def _rescue(args: argparse.Namespace) -> int:
    reporter = _reporter(args)
    options = RescueOptions(
        rpc=args.rpc,
        submit_via=args.submit_via,
        gas_multiplier=args.gas_multiplier,
        funding_timeout=args.funding_timeout,
    )
    frontend = Frontend(
        reporter=reporter,
        read_accounts=read_accounts,
        confirm=(lambda: True) if getattr(args, "yes", False) else _confirm,
    )
    load = partial(load_plan, args.plan)
    if args.debug_file is None:
        return rescue(args.command, load, options, frontend)
    try:
        file = _create_private_file(args.debug_file)
    except SessionError as e:
        reporter.message("error", str(e))
        return ExitCode.INVALID
    with file:
        code = rescue(args.command, load, options, frontend, debug=file)
    reporter.message(
        "info",
        f"Debug log written to {args.debug_file}. It has no private keys or signed "
        "transactions, but it does show the plan and every wallet address, so "
        "share it privately.",
    )
    return code


def _add_json_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json", action="store_true", help="print NDJSON events instead of text"
    )


def _add_rescue_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("plan", help="path to plan.json")
    parser.add_argument(
        "--rpc",
        default=os.environ.get(RPC_ENV),
        metavar="URL",
        help=(
            "override the network's public RPC URL. Prefer setting "
            f"{RPC_ENV}, which keeps an API key out of your shell history"
        ),
    )
    _add_json_argument(parser)
    parser.add_argument(
        "--debug-file",
        type=Path,
        metavar="FILE",
        help=(
            "also write a detailed log to a new file you can send to whoever is "
            "helping you. It leaves out private keys, signed transactions and RPC "
            "API keys, but shows the plan and wallet addresses"
        ),
    )
    parser.add_argument(
        "--funding-timeout",
        type=funding_timeout,
        default=engine.DEFAULT_FUNDING_TIMEOUT,
        metavar="SECONDS",
        help="how long to wait for the gas wallet to be funded (default: %(default)s)",
    )
    parser.add_argument(
        "--gas-multiplier",
        type=gas_multiplier,
        default=DEFAULT_GAS_MULTIPLIER,
        metavar="X",
        help=(
            "multiply each action's live gas estimate by X (default: "
            f"%(default)s; {MIN_GAS_MULTIPLIER}-{MAX_GAS_MULTIPLIER}). The plan's "
            "gas is always the minimum"
        ),
    )
    parser.set_defaults(handler=_rescue, submit_via=FLASHBOTS)


def _paragraphs(*texts: str) -> str:
    return "\n\n".join(textwrap.fill(text, HELP_WIDTH) for text in texts)


def _exit_codes(meanings: dict[ExitCode, str]) -> str:
    rows = (
        textwrap.fill(
            meaning,
            HELP_WIDTH,
            initial_indent=f"  {code.value:>3}  ",
            subsequent_indent=" " * 7,
        )
        for code, meaning in meanings.items()
    )
    return "Exit codes:\n" + "\n".join(rows)


def _root_epilog() -> str:
    flow = (
        "Typical flow:\n"
        "  eth-rescue gas-wallet new       a fresh wallet to pay fees (optional)\n"
        "  eth-rescue validate plan.json   check the plan offline, no keys\n"
        "  eth-rescue simulate plan.json   dry run on the relay, never sends\n"
        "  eth-rescue run plan.json        the rescue"
    )
    return f"{flow}\n\n" + _paragraphs(
        "Run `eth-rescue COMMAND --help` for details. `eth-rescue schema` and the "
        "examples/ folder describe the plan format.",
        f"Guide: {GUIDE_URL}",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = ArgumentParser(
        prog="eth-rescue",
        description=_paragraphs(
            "Rescue assets and contract control from a compromised Ethereum "
            "account through private Flashbots bundles, following a JSON plan."
        ),
        epilog=_root_epilog(),
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {app_version()}"
    )
    commands = parser.add_subparsers(
        dest="command", required=True, title="commands", metavar="COMMAND"
    )

    validate = commands.add_parser(
        "validate",
        help="check a plan file without touching the network",
        description=_paragraphs(
            "Check a plan file offline: the schema, address checksums, distinct "
            "wallets, the uint256 range and every call's calldata. Needs no keys "
            "and no network, and prints the actions the plan will run.",
            "Exits 0 if the plan is valid and 1 if it is not.",
        ),
    )
    validate.add_argument("plan", help="path to plan.json")
    _add_json_argument(validate)
    validate.set_defaults(handler=_validate)

    simulate = commands.add_parser(
        "simulate",
        help="build and simulate the rescue bundle without sending it",
        description=_paragraphs(
            "Build the phase-1 rescue bundle and simulate it on the Flashbots "
            "relay without sending it. Like `run`, it waits for the gas wallet to "
            "hold enough ETH first. The legacy fallback is not simulated.",
            KEYS_NOTE,
        ),
        epilog=_exit_codes(SIMULATE_EXIT_CODES),
    )
    _add_rescue_arguments(simulate)

    run = commands.add_parser(
        "run",
        help="simulate, confirm, and submit the rescue",
        description=_paragraphs(
            "Simulate the rescue bundle, ask once before sending, then submit it "
            "through Flashbots until it is included or options.max_blocks have "
            "passed. When options.legacy_fallback is on, actions that failed or "
            "never ran are then retried as direct transactions without asking "
            "again.",
            KEYS_NOTE,
        ),
        epilog=_exit_codes(RUN_EXIT_CODES),
    )
    _add_rescue_arguments(run)
    run.add_argument(
        "--yes", action="store_true", help="skip the send confirmation prompt"
    )
    run.add_argument(
        "--submit-via",
        choices=[FLASHBOTS, *PRIVATE_RPCS],
        default=FLASHBOTS,
        help=(
            "where to send the rescue (default: %(default)s). Try mevblocker when "
            "Flashbots bundles simulate cleanly but never land: it sends one "
            "private transaction, once, and watches for options.max_blocks (at "
            f"most {engine.MAX_PRIVATE_BLOCKS}). It needs options.legacy_fallback "
            "off and a rescue that fits in one transaction"
        ),
    )

    gas_wallet = commands.add_parser(
        "gas-wallet",
        help="gas wallet utilities",
        description="Gas wallet utilities.",
    )
    gas_wallet_commands = gas_wallet.add_subparsers(
        dest="gas_command", required=True, title="commands", metavar="COMMAND"
    )
    new_gas_wallet = gas_wallet_commands.add_parser(
        "new",
        help="generate a fresh gas wallet",
        description=_paragraphs(
            "Generate a fresh wallet to pay the rescue's fees and print its "
            "address and private key. Put the address in your plan as gas_wallet, "
            "and keep the key to recover any unused balance afterwards."
        ),
    )
    new_gas_wallet.add_argument(
        "--out",
        type=Path,
        metavar="FILE",
        help="write the private key to a new file readable only by you, "
        "instead of printing it",
    )
    new_gas_wallet.set_defaults(handler=_new_gas_wallet)

    schema = commands.add_parser(
        "schema",
        help="print the plan JSON Schema",
        description="Print the plan JSON Schema to stdout.",
    )
    schema.set_defaults(handler=_schema)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except KeyboardInterrupt:
        # Outside a rescue (e.g. at a key prompt); --json output stays NDJSON.
        message = "Interrupted. Nothing was sent."
        if getattr(args, "json", False):
            JsonReporter().message("warning", message)
        else:
            ui.warning(message)
        return ExitCode.INTERRUPTED
