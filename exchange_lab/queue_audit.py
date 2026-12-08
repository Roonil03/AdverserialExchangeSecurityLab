"""Compare one-lot FIFO probe truth with queue estimates from Level 2."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from enum import Enum
from hashlib import sha256
import json
from math import comb, fsum
from pathlib import Path
from random import Random

from .book import CancelIntent, Event, EventKind, Intent, InvariantViolation, OrderBook, OrderIntent, Side
from .market import FlowTrader, LiquidityProvider, MarketMaker, generate_workload


LATENCIES_US = (0, 100, 1_000)
PROBE_LOTS = 1
PRICE = 100
PREDICTION_THRESHOLD = 0.5
MAX_PROBES = 10_000
FORMAT_VERSION = 1


class ChangeKind(str, Enum):
    ADD = "add"
    CANCEL = "cancel"
    TRADE = "trade"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class LevelChange:
    tick_us: int
    kind: ChangeKind
    before_lots: int
    after_lots: int


@dataclass(frozen=True, slots=True)
class LevelTape:
    rows: tuple[LevelChange, ...]
    probe_row: int


@dataclass(frozen=True, slots=True)
class QueueEstimate:
    conservative_fills: int
    fill_probability: float


@dataclass(frozen=True, slots=True)
class _Episode:
    number: int
    source_order_ids: tuple[str, ...]
    background: tuple[Intent, ...]

    @property
    def probe_id(self) -> str:
        return f"probe-{self.number}"


@dataclass(frozen=True, slots=True)
class _ProbeResult:
    tape: LevelTape
    intents: tuple[Intent, ...]
    events: tuple[Event, ...]
    ahead_order_ids: tuple[str, ...]
    filled_lots: int


def _rest(tick_us: int, order_id: str, lots: int) -> OrderIntent:
    return OrderIntent(tick_us, "liquidity", order_id, Side.SELL, PRICE, lots)


def _trade(tick_us: int, order_id: str, lots: int) -> OrderIntent:
    return OrderIntent(tick_us, "aggressor", order_id, Side.BUY, PRICE, lots)


def _cancel(tick_us: int, order_id: str) -> CancelIntent:
    return CancelIntent(tick_us, "liquidity", order_id)


def _episodes(seed: int, probes: int) -> Iterator[_Episode]:
    workload = generate_workload(seed, probes)
    orders = [intent for intent in workload if isinstance(intent, OrderIntent)]
    maker = {order.tick: order for order in orders if order.owner == MarketMaker.owner and order.side == Side.SELL}
    liquidity = {order.tick: order for order in orders if order.owner == LiquidityProvider.owner}
    random = Random(f"queue-audit-{FORMAT_VERSION}:{seed}")
    for flow in (order for order in orders if order.owner == FlowTrader.owner):
        tick = flow.tick
        quote, depth = maker[tick], liquidity.get(tick)
        opening_lots = 22 + 4 * quote.quantity + random.randint(0, 20)
        cancel_lots = 10 + 3 * flow.quantity
        early_lots = 6 + flow.quantity
        middle_lots = 4 * (depth.quantity if depth is not None else quote.quantity)
        reserve_lots = 10 + 3 * quote.quantity + random.randint(0, 10)
        resting_lots = opening_lots + cancel_lots + early_lots + middle_lots
        early_trade = random.randint(1, resting_lots - 1)
        late_trade = random.randint(1, resting_lots - early_trade + reserve_lots)
        old, new = f"{flow.order_id}-old", f"{flow.order_id}-new"
        reserve, later = f"{flow.order_id}-reserve", f"{flow.order_id}-later"
        yield _Episode(
            tick + 1,
            (quote.order_id, flow.order_id) + ((depth.order_id,) if depth is not None else ()),
            (
                _rest(0, f"{quote.order_id}-anchor", opening_lots),
                _rest(0, old, cancel_lots),
                _rest(40, f"{flow.order_id}-early", early_lots),
                _rest(120, new, cancel_lots),
                _rest(150, f"{flow.order_id}-middle", middle_lots),
                _cancel(200, random.choice((old, new))),
                _trade(350, f"{flow.order_id}-early-trade", early_trade),
                _rest(760, reserve, reserve_lots),
                _rest(1_130, later, reserve_lots),
                _cancel(1_190, random.choice((reserve, later))),
                _trade(1_250, f"{flow.order_id}-late-trade", late_trade),
            ),
        )


def _replay_probe(episode: _Episode, arrival_us: int) -> _ProbeResult:
    probe = OrderIntent(arrival_us, "probe", episode.probe_id, Side.SELL, PRICE, PROBE_LOTS)
    intents = tuple(sorted((*episode.background, probe), key=lambda intent: intent.tick))
    book = OrderBook()
    rows = []
    ahead_ids = ()
    ahead = ()
    probe_row = 0
    size = 0
    for intent in intents:
        if intent is probe:
            probe_row = len(rows)
            ahead_ids = tuple(order.order_id for order in ahead)
        book.apply(intent)
        ahead = book.snapshot().asks
        new_size = sum(order.remaining for order in ahead if order.price == PRICE)
        if intent is probe and new_size != size + PROBE_LOTS:
            raise InvariantViolation("the queue audit probe must rest in full on arrival")
        if new_size != size:
            if isinstance(intent, CancelIntent):
                kind = ChangeKind.CANCEL
            else:
                kind = ChangeKind.ADD if intent.side == Side.SELL else ChangeKind.TRADE
            rows.append(LevelChange(intent.tick, kind, size, new_size))
        size = new_size
    book.check_invariants()
    events = book.events
    filled = sum(
        event.quantity for event in events
        if event.kind == EventKind.FILL and event.counterparty_order_id == probe.order_id
    )
    if not 0 <= filled <= PROBE_LOTS:
        raise InvariantViolation("canonical fill exceeds probe size")
    return _ProbeResult(LevelTape(tuple(rows), probe_row), intents, events, ahead_ids, filled)


def _cancel_distribution(open_positions: dict[int, float], other_lots: int, removed: int) -> dict[int, float]:
    """Remove uniformly chosen lots without using canonical order IDs."""
    updated: dict[int, float] = defaultdict(float)
    combinations = comb(other_lots, removed)
    for ahead, mass in open_positions.items():
        behind = other_lots - ahead
        minimum = max(0, removed - behind)
        maximum = min(removed, ahead)
        for canceled_ahead in range(minimum, maximum + 1):
            weight = comb(ahead, canceled_ahead) * comb(behind, removed - canceled_ahead)
            updated[ahead - canceled_ahead] += mass * (weight / combinations)
    return dict(updated)


def estimate_queue(tape: LevelTape) -> QueueEstimate:
    """Estimate a probe's fill using aggregated quantities and public change types."""
    conservative_ahead: int | None = tape.rows[tape.probe_row].before_lots
    open_positions = {conservative_ahead: 1.0}
    for row in tape.rows[tape.probe_row + 1:]:
        removed = row.before_lots - row.after_lots
        if removed <= 0:
            continue
        if row.kind == ChangeKind.TRADE:
            open_positions = {ahead - removed: mass for ahead, mass in open_positions.items() if ahead >= removed}
            if conservative_ahead is not None:
                conservative_ahead -= removed
                if conservative_ahead < 0:
                    conservative_ahead = None
        elif row.after_lots == 0:
            if row.kind == ChangeKind.CANCEL:
                # Background cancels cannot remove the probe. It must have filled earlier.
                return QueueEstimate(PROBE_LOTS, 1.0)
            # An unclassified disappearance leaves no observable queue to follow.
            break
        else:
            if conservative_ahead is not None:
                conservative_ahead = min(conservative_ahead, row.after_lots - PROBE_LOTS)
            open_positions = _cancel_distribution(open_positions, row.before_lots - PROBE_LOTS, removed)
    probability = max(0.0, min(1.0, 1.0 - fsum(open_positions.values())))
    return QueueEstimate(int(conservative_ahead is None), probability)


@dataclass
class _Scores:
    probes: int = 0
    true_fills: int = 0
    predicted_fills: int = 0
    false_fills: int = 0
    missed_fills: int = 0
    probability_sum: float = 0.0
    squared_error_sum: float = 0.0

    def add(self, truth: int, probability: float) -> bool:
        predicted = probability >= PREDICTION_THRESHOLD
        self.probes += 1
        self.true_fills += truth
        self.predicted_fills += predicted
        self.false_fills += predicted and not truth
        self.missed_fills += truth and not predicted
        self.probability_sum += probability
        self.squared_error_sum += (probability - truth) ** 2
        return predicted != truth

    def report(self) -> dict:
        truth_rate = self.true_fills / self.probes
        predicted_rate = self.predicted_fills / self.probes
        expected_rate = self.probability_sum / self.probes
        no_fills = self.probes - self.true_fills
        return {
            "filled_probes": self.predicted_fills,
            "threshold_fill_rate": predicted_rate,
            "threshold_fill_rate_error_pp": 100 * (predicted_rate - truth_rate),
            "expected_fill_rate": expected_rate,
            "expected_fill_rate_error_pp": 100 * (expected_rate - truth_rate),
            "false_fills": self.false_fills,
            "false_fill_denominator": no_fills,
            "false_fill_rate": self.false_fills / no_fills if no_fills else None,
            "missed_fills": self.missed_fills,
            "miss_denominator": self.true_fills,
            "miss_rate": self.missed_fills / self.true_fills if self.true_fills else None,
            "brier_score": self.squared_error_sum / self.probes,
        }


def _trace(episode: _Episode, result: _ProbeResult, estimate: QueueEstimate) -> dict:
    conservative = estimate.conservative_fills == PROBE_LOTS
    probabilistic = estimate.fill_probability >= PREDICTION_THRESHOLD
    truth = result.filled_lots == PROBE_LOTS
    return {
        "probe_number": episode.number,
        "probe_order_id": episode.probe_id,
        "source_order_ids": list(episode.source_order_ids),
        "canonical_orders_ahead_at_arrival": list(result.ahead_order_ids),
        "canonical_intents": [asdict(intent) for intent in result.intents],
        "canonical_events": [asdict(event) for event in result.events],
        "canonical_filled_lots": result.filled_lots,
        "l2_probe_row_index": result.tape.probe_row,
        "l2_rows": [asdict(row) for row in result.tape.rows],
        "estimates": asdict(estimate),
        "threshold_predictions": {"conservative": conservative, "probabilistic": probabilistic},
        "threshold_disagreements": {
            "conservative_vs_fifo": conservative != truth,
            "probabilistic_vs_fifo": probabilistic != truth,
            "between_models": conservative != probabilistic,
        },
    }


def hand_fixture() -> dict:
    """Show two ID histories compatible with the same displayed Level 2 tape."""
    shared = (_rest(0, "old-sixty", 60), _rest(0, "old-forty", 40), _rest(10, "later-sixty", 60))
    histories = {}
    for label, canceled in (("cancel_ahead", "old-sixty"), ("cancel_behind", "later-sixty")):
        episode = _Episode(0, (), (*shared, _cancel(20, canceled), _trade(30, "fifty-lot-trade", 50)))
        result = _replay_probe(episode, 0)
        histories[label] = _trace(episode, result, estimate_queue(result.tape))
    return histories


def audit_queue(seed: int = 7, probes: int = MAX_PROBES, *, trace_limit: int = 1) -> dict:
    if type(probes) is not int or not 1 <= probes <= MAX_PROBES:
        raise ValueError(f"probes must be between 1 and {MAX_PROBES}")
    if type(trace_limit) is not int or not 0 <= trace_limit <= MAX_PROBES:
        raise ValueError(f"trace_limit must be between 0 and {MAX_PROBES}")
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    episodes = tuple(_episodes(seed, probes))
    dataset_hash = sha256()
    scorecards = {latency: (_Scores(), _Scores()) for latency in LATENCIES_US}
    disagreements = {latency: Counter() for latency in LATENCIES_US}
    traces = {latency: [] for latency in LATENCIES_US}
    for episode in episodes:
        packed = json.dumps(asdict(episode), sort_keys=True, separators=(",", ":"))
        dataset_hash.update(packed.encode("ascii") + b"\n")
        for latency, (conservative, probabilistic) in scorecards.items():
            result = _replay_probe(episode, latency)
            estimate = estimate_queue(result.tape)
            conservative_mismatch = conservative.add(result.filled_lots, float(estimate.conservative_fills))
            probabilistic_mismatch = probabilistic.add(result.filled_lots, estimate.fill_probability)
            if conservative_mismatch or probabilistic_mismatch:
                counts = disagreements[latency]
                counts["either_model_vs_fifo"] += 1
                counts["both_models_vs_fifo"] += conservative_mismatch and probabilistic_mismatch
                counts["between_models"] += conservative_mismatch != probabilistic_mismatch
                if len(traces[latency]) < trace_limit:
                    traces[latency].append(_trace(episode, result, estimate))
    return {
        "manifest": {
            "format_version": FORMAT_VERSION,
            "seed": seed,
            "probes_per_latency": probes,
            "modeled_latency_us": list(LATENCIES_US),
            "probe_lots": PROBE_LOTS,
            "side": Side.SELL.value,
            "price_ticks": PRICE,
            "prediction_threshold": PREDICTION_THRESHOLD,
            "background_sha256": dataset_hash.hexdigest(),
            "same_tick_priority": "background_before_probe",
            "trace_limit_per_latency": trace_limit,
            "public_observations": "level_size_before_after_and_known_change_type_without_order_ids",
            "conservative_model": "allocate_cancels_behind_before_advancing",
            "probabilistic_model": "uniform_lot_cancel_without_replacement",
            "unknown_reduction": "assume_cancel_and_stop_if_level_disappears",
        },
        "latencies": [
            {
                "latency_us": latency,
                "probes": probes,
                "fifo_fills": conservative.true_fills,
                "fifo_fill_rate": conservative.true_fills / probes,
                "conservative": conservative.report(),
                "probabilistic": probabilistic.report(),
                "disagreement_counts": {
                    key: disagreements[latency][key]
                    for key in ("either_model_vs_fifo", "both_models_vs_fifo", "between_models")
                },
                "disagreement_traces": traces[latency],
            }
            for latency, (conservative, probabilistic) in scorecards.items()
        ],
        "hand_fixture": hand_fixture(),
    }


def main() -> None:
    from .__main__ import _write_evidence

    parser = argparse.ArgumentParser(description="Measure Level 2 queue estimates against FIFO probe fills.")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--probes", type=int, default=MAX_PROBES)
    parser.add_argument("--trace-limit", type=int, default=1, help="maximum disagreement traces per latency")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        report = audit_queue(args.seed, args.probes, trace_limit=args.trace_limit)
        if args.output is not None:
            _write_evidence(args.output, report)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
