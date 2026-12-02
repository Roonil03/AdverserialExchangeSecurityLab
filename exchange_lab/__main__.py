"""Command-line entry point for a clean exchange replay."""

import argparse
import json

from . import REPLAY_FORMAT_VERSION, generate_workload, replay


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay a synthetic exchange workload locally.")
    parser.add_argument("--seed", type=int, default=1, help="seed for synthetic order flow")
    parser.add_argument("--steps", type=int, default=100, help="number of workload generation ticks")
    args = parser.parse_args()
    try:
        workload = generate_workload(args.seed, args.steps)
    except ValueError as error:
        parser.error(str(error))
    result = replay(workload)
    print(json.dumps({
        "format_version": REPLAY_FORMAT_VERSION,
        "seed": args.seed,
        "steps": args.steps,
        "intents": len(workload),
        "events": len(result.events),
        "trades": result.trade_count,
        "executed_lots": result.executed_lots,
        "workload_hash": result.workload_hash,
        "event_hash": result.event_hash,
        "state_hash": result.state_hash,
    }, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
