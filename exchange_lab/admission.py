"""Compare matched synthetic workloads with different order arrival times."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
import json

from .book import EventKind, Intent, OrderIntent
from .market import FlowTrader, MAX_WORKLOAD_STEPS, REPLAY_FORMAT_VERSION, generate_workload, replay
from .metrics import market_metrics


MAX_DELAY = 64
MAX_DELAYED_SUBMITS = 16


@dataclass(frozen=True, slots=True)
class AdmissionSchedule:
    """Delay a bounded, regularly spaced subset of baseline flow submissions."""

    first: int = 3
    every: int = 5
    count: int = 8
    ticks: int = 4

    def __post_init__(self) -> None:
        for name, limit in (
            ("first", MAX_WORKLOAD_STEPS), ("every", MAX_WORKLOAD_STEPS),
            ("count", MAX_DELAYED_SUBMITS), ("ticks", MAX_DELAY),
        ):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= limit:
                raise ValueError(f"{name} must be an integer between 1 and {limit}")


def _run(workload: tuple[Intent, ...], delays: dict[str, int], max_age: int | None) -> dict:
    admitted: list[Intent] = []
    ages: list[int] = []
    delayed_arrivals: dict[str, int] = {}
    expired = 0
    for intent in workload:
        if isinstance(intent, OrderIntent):
            arrival_tick = intent.tick + delays.get(intent.order_id, 0)
            age = arrival_tick - intent.tick
            ages.append(age)
            if age:
                delayed_arrivals[intent.order_id] = arrival_tick
            if max_age is not None and age > max_age:
                expired += 1
                continue
            if age:
                intent = replace(intent, tick=arrival_tick)
        admitted.append(intent)

    exchange = replay(admitted)
    market, participants, rejections = market_metrics(exchange)
    prearrival_cancels = sum(
        event.kind == EventKind.REJECTED and event.reason == "unknown_order"
        and event.order_id in delayed_arrivals and event.tick < delayed_arrivals[event.order_id]
        for event in exchange.events
    )
    return {
        "market": market,
        "participants": participants,
        "admission": {
            "admitted_workload_hash": exchange.workload_hash,
            "max_age": max_age,
            "submit_attempts": len(ages),
            "delayed_submits": len(delayed_arrivals),
            "expired_submits": expired,
            "max_arrival_latency_ticks": max(ages, default=None),
            "mean_arrival_latency_ticks": sum(ages) / len(ages) if ages else None,
            "prearrival_cancel_rejections": prearrival_cancels,
            "exchange_rejections": rejections,
            "invariant_violations": 0,
        },
    }


def compare_admission(
    seed: int, steps: int = 40, *, schedule: AdmissionSchedule | None = None, max_age: int = 2,
) -> dict:
    """Compare matched clean and delayed inputs with and without an age guard."""
    if type(max_age) is not int or not 0 <= max_age <= MAX_DELAY:
        raise ValueError(f"max_age must be an integer between 0 and {MAX_DELAY}")
    schedule = AdmissionSchedule() if schedule is None else schedule
    if not isinstance(schedule, AdmissionSchedule):
        raise TypeError("expected a typed AdmissionSchedule")

    workload = generate_workload(seed, steps)
    flow_orders = [
        intent.order_id for intent in workload if isinstance(intent, OrderIntent) and intent.owner == FlowTrader.owner
    ]
    delayed = {order_id: schedule.ticks for order_id in flow_orders[schedule.first - 1::schedule.every][:schedule.count]}
    runs = {
        "clean": _run(workload, {}, None),
        "scenario": _run(workload, delayed, None),
        "defended": _run(workload, delayed, max_age),
        "clean_defended": _run(workload, {}, max_age),
    }
    delta_fields = ("pnl", "max_drawdown", "fills", "filled_lots", "fill_rate", "avg_slippage_ticks", "inventory")
    baseline = runs["clean"]["participants"]
    deltas = {}
    for arm in ("scenario", "defended", "clean_defended"):
        deltas[arm] = {}
        for owner, row in runs[arm]["participants"].items():
            prior = baseline[owner]
            deltas[arm][owner] = {
                field: row[field] - prior[field] if row[field] is not None and prior[field] is not None else None
                for field in delta_fields
            }
    return {
        "manifest": {
            "format_version": 1, "engine_replay_format_version": REPLAY_FORMAT_VERSION,
            "seed": seed, "steps": steps, "schedule": asdict(schedule), "max_age": max_age,
            "source_workload_hash": runs["clean"]["admission"]["admitted_workload_hash"],
            "delayed_order_ids": list(delayed),
        },
        "runs": runs,
        "participant_deltas_from_clean": deltas,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare synthetic order admission scenarios.")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--steps", type=int, default=40)
    parser.add_argument("--max-age", type=int, default=2)
    args = parser.parse_args()
    try:
        report = compare_admission(args.seed, args.steps, max_age=args.max_age)
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
