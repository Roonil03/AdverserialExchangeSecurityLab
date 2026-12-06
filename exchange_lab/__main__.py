"""Command-line entry point for local exchange experiments."""

import argparse
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from . import REPLAY_FORMAT_VERSION, generate_workload, replay
from .book import Intent, InvariantViolation, normalize_intent
from .feed_sources import KRAKEN_DEPTHS
from .market_data import DEFAULT_FEED_LIMIT, replay_feed
from .scenarios import Scenario
from .trials import compare
from .worker import WorkerError, decide


DEFAULT_SCENARIO = Path(__file__).resolve().parents[1] / "examples" / "scenario.json"
MAX_SCENARIO_BYTES = 64 * 1024
MAX_COMPARE_STEPS = 1_000


def _clean_replay(seed: int, steps: int) -> None:
    workload = generate_workload(seed, steps)
    result = replay(workload)
    print(json.dumps({
        "format_version": REPLAY_FORMAT_VERSION,
        "seed": seed,
        "steps": steps,
        "intents": len(workload),
        "events": len(result.events),
        "trades": result.trade_count,
        "executed_lots": result.executed_lots,
        "workload_hash": result.workload_hash,
        "event_hash": result.event_hash,
        "state_hash": result.state_hash,
    }, indent=2, sort_keys=True))


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _load_scenario(path: Path) -> Scenario:
    try:
        if not path.is_file():
            raise ValueError(f"scenario must be a regular file ({path})")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError(f"scenario must be a regular file ({path})")
            contents = source.read(MAX_SCENARIO_BYTES + 1)
    except OSError as error:
        raise ValueError(f"could not read scenario file {path} ({error.strerror})") from None
    if len(contents) > MAX_SCENARIO_BYTES:
        raise ValueError(f"scenario file exceeds {MAX_SCENARIO_BYTES} bytes ({path})")
    try:
        data = json.loads(contents.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
        return Scenario.from_dict(data)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"invalid scenario {path} ({error})") from None


def _guest_intents(agent: Path, seed: int, steps: int) -> tuple[Intent, ...]:
    tick = steps // 2
    workload = generate_workload(seed, steps)
    book = replay(intent for intent in workload if intent.tick < tick).snapshot
    snapshot = {
        "tick": tick,
        "seed": seed,
        "best_bid": book.bids[0].price if book.bids else None,
        "best_ask": book.asks[0].price if book.asks else None,
    }
    intents = []
    for row in decide(agent, snapshot):
        intent = normalize_intent(row, tick=tick, owner="guest")
        # Preserve submit/cancel identity without granting access to the built-in order IDs.
        digest = hashlib.sha256(intent.order_id.encode("ascii")).hexdigest()[:58]
        intents.append(replace(intent, order_id=f"guest-{digest}"))
    return tuple(intents)


@contextmanager
def _atomic_text_output(path: Path):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, prefix=f".{path.name}.", delete=False,
        ) as output:
            temporary = Path(output.name)
            yield output
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _write_evidence(path: Path, report: dict) -> None:
    with _atomic_text_output(path) as output:
        json.dump(report, output, indent=2, sort_keys=True, allow_nan=False)
        output.write("\n")


def _run_feed_replay(args: argparse.Namespace) -> dict:
    if args.output is not None:
        for source in (args.input, args.orderbook):
            if source is not None and (
                args.output.resolve() == source.resolve()
                or (args.output.exists() and source.exists() and args.output.samefile(source))
            ):
                raise ValueError("the report output must be different from the feed inputs")
    report = replay_feed(args.source, args.input, orderbook=args.orderbook, depth=args.depth, limit=args.limit)
    if args.output is not None and report["status"] == "ok":
        try:
            _write_evidence(args.output, report)
        except OSError as error:
            raise ValueError(f"could not write replay report to {args.output} ({error.strerror})") from None
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    return report


def _run_kraken_capture(args: argparse.Namespace) -> None:
    from .kraken_capture import capture_kraken

    if args.output.suffix.lower() != ".ndjson":
        raise ValueError("Kraken capture output must have the .ndjson extension")
    try:
        with _atomic_text_output(args.output) as output:
            count = capture_kraken(output, symbol=args.symbol, depth=args.depth, seconds=args.seconds)
    except OSError as error:
        raise ValueError(f"could not write capture to {args.output} ({error.strerror})") from None
    print(f"Saved {count} Kraken messages for {args.symbol} to {args.output}")


def _percent(ratio: float | None) -> str:
    return f"{ratio:.1%}" if ratio is not None else "n/a"


def _print_summary(report: dict) -> None:
    manifest = report["manifest"]
    clean = report["runs"]["clean"]
    market = clean["market"]
    print(f"Comparison for seed {manifest['seed']}, {manifest['steps']} steps, scenario {manifest['scenario']['name']}")
    print("\nTrading across all arms")
    print(f"  {market['canonical_events']} canonical events, {market['trades']} trades, {market['executed_lots']} executed lots")
    for owner, row in clean["participants"].items():
        print(f"  {owner}  P&L {row['pnl']:+d}  inventory {row['inventory']:+d} lots  fill rate {_percent(row['fill_rate'])}")
    print("\nFeed security")
    for arm, run in report["runs"].items():
        row = run["security"]
        print(
            f"  {arm:<14} {row['delivered_events']} delivered  {row['forwarded_events']} forwarded  "
            f"{row['true_positives']} detections  {row['false_alerts']} false alerts  {row['false_negatives']} missed  "
            f"{_percent(row['timely_availability'])} timely availability"
        )


def _run_comparison(args: argparse.Namespace) -> None:
    if not 1 <= args.steps <= MAX_COMPARE_STEPS:
        raise ValueError(f"comparison steps must be between 1 and {MAX_COMPARE_STEPS}")
    scenario = _load_scenario(args.scenario)
    try:
        extra = _guest_intents(args.agent, args.seed, args.steps) if args.agent is not None else ()
    except WorkerError as error:
        raise ValueError(f"custom agent failed ({error})") from None
    report = compare(args.seed, args.steps, scenario=scenario, extra_intents=extra, include_evidence=args.output is not None)
    if args.output is not None:
        try:
            _write_evidence(args.output, report)
        except OSError as error:
            raise ValueError(f"could not write evidence to {args.output} ({error.strerror})") from None
    if report["status"] != "ok":
        raise ValueError(f"comparison failed ({report['failure']['detail']})")
    _print_summary(report)
    if args.output is not None:
        print(f"\nSaved evidence to {args.output}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Replay synthetic exchange workloads and captured market data.")
    parser.add_argument("--seed", type=int, default=1, help="seed for synthetic order flow")
    parser.add_argument("--steps", type=int, default=100, help="number of workload generation ticks")
    commands = parser.add_subparsers(dest="command")
    comparison = commands.add_parser("compare", help="compare clean, faulted and defended feed delivery")
    comparison.add_argument("--seed", type=int, default=argparse.SUPPRESS, help="seed for synthetic order flow")
    comparison.add_argument("--steps", type=int, default=argparse.SUPPRESS, help="number of workload generation ticks")
    comparison.add_argument("--scenario", type=Path, default=DEFAULT_SCENARIO, help="scenario JSON (default: bundled fixture)")
    comparison.add_argument("--agent", type=Path, help="Python agent file for one isolated decision")
    comparison.add_argument("--output", type=Path, help="save the full JSON replay evidence")
    performance = commands.add_parser("benchmark", help="measure local clean replay runtime")
    performance.add_argument("--steps", type=int, default=argparse.SUPPRESS, help="number of workload generation ticks")
    performance.add_argument("--seeds", type=int, nargs="+", default=[7, 17, 29], help="seeds to benchmark")
    performance.add_argument("--repeats", type=int, default=3, help="repetitions per seed")
    feed = commands.add_parser("replay-feed", help="reconstruct a recorded market-data book offline")
    feed.add_argument("source", choices=("kraken", "lobster", "tardis"))
    feed.add_argument("input", type=Path, help="Kraken NDJSON, LOBSTER message CSV, or Tardis incremental_book_L2 CSV")
    feed.add_argument("--orderbook", type=Path, help="paired LOBSTER orderbook CSV")
    feed.add_argument("--depth", type=int, choices=KRAKEN_DEPTHS, help="Kraken capture depth (default: 10)")
    feed.add_argument("--limit", type=int, default=DEFAULT_FEED_LIMIT, help="maximum book frames to process (default: 10000)")
    feed.add_argument("--output", type=Path, help="also save the JSON report to this path")
    capture = commands.add_parser("capture-kraken", help="record a bounded public Kraken WebSocket session")
    capture.add_argument("--symbol", default="BTC/USD", help="one Kraken spot pair (default: BTC/USD)")
    capture.add_argument("--depth", type=int, choices=KRAKEN_DEPTHS, default=10, help="levels per side (default: 10)")
    capture.add_argument("--seconds", type=int, default=30, help="capture duration after subscribing (default: 30)")
    capture.add_argument("--output", type=Path, required=True, help="destination .ndjson file")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "compare":
            _run_comparison(args)
        elif args.command == "benchmark":
            from .benchmark import benchmark

            print(json.dumps(benchmark(args.seeds, args.steps, args.repeats), indent=2, sort_keys=True, allow_nan=False))
        elif args.command == "replay-feed":
            if _run_feed_replay(args)["status"] != "ok":
                parser.exit(1, "feed replay found a reference mismatch; see the JSON report\n")
        elif args.command == "capture-kraken":
            _run_kraken_capture(args)
        else:
            _clean_replay(args.seed, args.steps)
    except (ValueError, InvariantViolation) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
