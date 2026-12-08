"""Measure passive quote inference as the public depth tape loses information."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from enum import Enum
from hashlib import sha256
import json
from pathlib import Path

from .book import CancelIntent, EventKind, InvariantViolation, OrderBook, OrderIntent, Side
from .queue_audit import ChangeKind, LATENCIES_US, MAX_PROBES, PRICE, LevelChange, _Episode, _episodes


FORMAT_VERSION = 1
HELD_OUT_SEED = 20261209
SEED_BLOCKS = 5
SNAPSHOT_US = 250
MAX_SNAPSHOT_ROWS = 10_000
MAX_QUOTE_LOTS = 1024
SNAPSHOT_CHURN_LOTS = 12
MATERIAL_TIME_US = 100
ANY_FILL_THRESHOLD = 0.5
AUDIT_END_US = 1_500
PROBE_SIZES = (1, 5, 10)


class View(str, Enum):
    LABELED = "labeled"
    UNLABELED = "unlabeled"
    SNAPSHOTS = "snapshots"


@dataclass(frozen=True, slots=True)
class TimedFill:
    tick_us: int
    lots: float


@dataclass(frozen=True, slots=True)
class DepthEstimate:
    expected_lots: float
    fill_probability: float
    timed_fills: tuple[TimedFill, ...]
    conservative_timed_fills: tuple[TimedFill, ...]
    conditional_first_fill_us: float | None
    minimum_lots: int
    maximum_lots: int
    earliest_fill_us: int | None
    latest_first_fill_us: int | None
    indeterminate: bool
    retained_witnesses: int


def _validate_depth(rows: tuple[LevelChange, ...], opening_lots: int) -> None:
    if type(opening_lots) is not int or opening_lots < 0:
        raise ValueError("opening lots must be a nonnegative integer")
    tick, depth = 0, opening_lots
    for row in rows:
        if (
            not isinstance(row, LevelChange) or not isinstance(row.kind, ChangeKind)
            or type(row.tick_us) is not int or row.tick_us < tick
            or type(row.before_lots) is not int or row.before_lots != depth
            or type(row.after_lots) is not int or row.after_lots < 0
            or (row.kind == ChangeKind.ADD and row.after_lots < row.before_lots)
            or (row.kind in (ChangeKind.CANCEL, ChangeKind.TRADE) and row.after_lots > row.before_lots)
        ):
            raise ValueError("depth rows must stay chronological and contiguous with their change types")
        tick, depth = row.tick_us, row.after_lots


def project_depth(
    rows: Iterable[LevelChange], view: View | str, *, opening_lots: int,
    start_us: int, end_us: int, snapshot_us: int = SNAPSHOT_US,
) -> tuple[LevelChange, ...]:
    """Construct one public view after placement from that price level's labeled tape."""
    view = View(view)
    rows = tuple(rows)
    _validate_depth(rows, opening_lots)
    if type(start_us) is not int or type(end_us) is not int or not 0 <= start_us <= end_us:
        raise ValueError("invalid observation window")
    if type(snapshot_us) is not int or snapshot_us <= 0:
        raise ValueError("snapshot spacing must be a positive integer")
    if rows and (rows[0].tick_us < start_us or rows[-1].tick_us > end_us):
        raise ValueError("depth rows must fall inside the observation window")
    if view == View.LABELED:
        return rows
    if view == View.UNLABELED:
        return tuple(
            LevelChange(
                row.tick_us, ChangeKind.ADD if row.before_lots < row.after_lots else ChangeKind.UNKNOWN,
                row.before_lots, row.after_lots,
            )
            for row in rows
        )

    samples = range(start_us + snapshot_us, end_us + 1, snapshot_us)
    if len(samples) + 1 > MAX_SNAPSHOT_ROWS:
        raise ValueError("observation window contains too many snapshots")
    index = 0
    depth = opening_lots
    snapshots = [LevelChange(start_us, ChangeKind.UNKNOWN, opening_lots, opening_lots)]
    for tick in samples:
        previous = depth
        while index < len(rows) and rows[index].tick_us <= tick:
            depth = rows[index].after_lots
            index += 1
        snapshots.append(LevelChange(tick, ChangeKind.UNKNOWN, previous, depth))
    return tuple(snapshots)


@dataclass(slots=True)
class _Witness:
    ahead: int
    remaining: int
    fills: list[tuple[int, int]] = field(default_factory=list)

    def trade(self, quantity: int, tick_us: int) -> None:
        fill = min(self.remaining, max(0, quantity - self.ahead))
        self.ahead = max(0, self.ahead - quantity)
        if fill:
            self.remaining -= fill
            self.fills.append((tick_us, fill))


def _witness(
    rows: tuple[LevelChange, ...], view: View, opening_lots: int, quote_lots: int,
    quote_in_depth: bool, cancel_position: int, unknown_trade_share: int, churn_cap: int,
) -> _Witness | None:
    path = _Witness(opening_lots - quote_lots if quote_in_depth else opening_lots, quote_lots)
    for row in rows:
        if not path.remaining:
            break
        before = row.before_lots
        removed = max(0, before - row.after_lots)
        if view == View.SNAPSHOTS:
            # A window can hide removal followed by later-priority replenishment.
            removed += min(churn_cap, before, row.after_lots)
        if not removed:
            continue
        if row.kind == ChangeKind.TRADE:
            traded = removed
        elif row.kind == ChangeKind.CANCEL:
            traded = 0
        else:
            # A disappearance may require a trade when cancellations alone cannot remove the quote.
            quote_depth = path.remaining if quote_in_depth else 0
            must_fill = max(0, removed - (before - quote_depth))
            minimum_trade = path.ahead + must_fill if must_fill else 0
            traded = max(minimum_trade, removed * unknown_trade_share // 2)

        path.trade(traded, row.tick_us)
        canceled = removed - traded
        quote_depth = path.remaining if quote_in_depth else 0
        other_lots = before - traded - quote_depth
        if canceled > other_lots:
            return None
        behind = other_lots - path.ahead
        lower = max(0, canceled - behind)
        upper = min(canceled, path.ahead)
        path.ahead -= lower + (upper - lower) * cancel_position // 2
    return path


def _expected_timed_fills(paths: list[_Witness], quote_lots: int) -> tuple[TimedFill, ...]:
    lots_by_tick: Counter[int] = Counter()
    for path in paths:
        if (
            not 0 <= path.remaining <= quote_lots
            or sum(lots for _, lots in path.fills) != quote_lots - path.remaining
            or any(lots <= 0 for _, lots in path.fills)
        ):
            raise InvariantViolation("witness fills do not conserve the quote quantity")
        for tick, lots in path.fills:
            lots_by_tick[tick] += lots
    remaining = float(quote_lots)
    timed_fills = []
    for tick, total in sorted(lots_by_tick.items()):
        lots = min(remaining, total / len(paths))
        if lots > 0:
            timed_fills.append(TimedFill(tick, lots))
            remaining -= lots
    return tuple(timed_fills)


def estimate_depth(
    rows: Iterable[LevelChange], view: View | str, *, opening_lots: int,
    quote_lots: int, quote_in_depth: bool = True,
) -> DepthEstimate:
    """Score fixed feasible histories without order identity or exact fill data."""
    view = View(view)
    rows = tuple(rows)
    _validate_depth(rows, opening_lots)
    if type(quote_lots) is not int or not 1 <= quote_lots <= MAX_QUOTE_LOTS:
        raise ValueError(f"quote lots must be between 1 and {MAX_QUOTE_LOTS}")
    if type(quote_in_depth) is not bool or (quote_in_depth and opening_lots < quote_lots):
        raise ValueError("opening depth must include the full quote for an inclusive view")
    lower_timing_bounds = {}
    witness_rows = rows
    churn_caps = (0,)
    if view == View.SNAPSHOTS:
        if not rows or rows[0].before_lots != rows[0].after_lots or any(row.kind != ChangeKind.UNKNOWN for row in rows):
            raise ValueError("snapshot depth needs an opening anchor followed by unlabeled samples")
        lower_timing_bounds = {after.tick_us: before.tick_us for before, after in zip(rows, rows[1:])}
        witness_rows = rows[1:]
        churn_caps = (0, SNAPSHOT_CHURN_LOTS)
    trade_shares = (0, 1, 2) if any(row.kind == ChangeKind.UNKNOWN for row in witness_rows) else (0,)
    paths = [
        path
        for cancel_position in (0, 1, 2)
        for trade_share in trade_shares
        for churn_cap in churn_caps
        if (path := _witness(witness_rows, view, opening_lots, quote_lots, quote_in_depth,
                             cancel_position, trade_share, churn_cap)) is not None
    ]
    if not paths:
        raise ValueError("the depth tape is inconsistent with the quoted level")

    pessimistic = max(paths, key=lambda path: (path.remaining, path.fills[0][0] if path.fills else 0))
    first_ticks = [path.fills[0][0] for path in paths if path.fills]
    minimum = quote_lots - pessimistic.remaining
    maximum = quote_lots - min(path.remaining for path in paths)
    lower_ticks = [lower_timing_bounds.get(tick, tick) for tick in first_ticks]
    earliest, latest = (min(lower_ticks), max(first_ticks)) if first_ticks else (None, None)
    timing_point = (sum(lower_ticks) + sum(first_ticks)) / (2 * len(first_ticks)) if first_ticks else None
    timing_differs = earliest is not None and latest - earliest >= MATERIAL_TIME_US
    return DepthEstimate(
        expected_lots=sum(quote_lots - path.remaining for path in paths) / len(paths),
        fill_probability=len(first_ticks) / len(paths),
        timed_fills=_expected_timed_fills(paths, quote_lots),
        conservative_timed_fills=tuple(TimedFill(tick, float(lots)) for tick, lots in pessimistic.fills),
        conditional_first_fill_us=timing_point,
        minimum_lots=minimum,
        maximum_lots=maximum,
        earliest_fill_us=earliest,
        latest_first_fill_us=latest,
        indeterminate=minimum != maximum or timing_differs,
        retained_witnesses=len(paths),
    )


@dataclass(frozen=True, slots=True)
class _Replay:
    opening_lots: int
    rows: tuple[LevelChange, ...]
    fills: tuple[TimedFill, ...]


def _replay(episode: _Episode, arrival_us: int, quote_lots: int) -> _Replay:
    probe = OrderIntent(arrival_us, "probe", episode.probe_id, Side.SELL, PRICE, quote_lots)
    intents = sorted((*episode.background, probe), key=lambda intent: intent.tick)
    book = OrderBook()
    rows = []
    opening_lots = None
    before = 0
    for intent in intents:
        book.apply(intent)
        after = sum(order.remaining for order in book.snapshot().asks if order.price == PRICE)
        if intent is probe:
            if after - before != quote_lots:
                raise InvariantViolation("resolution audit quote must rest in full")
            opening_lots = after
        elif opening_lots is not None and before != after:
            if isinstance(intent, CancelIntent):
                kind = ChangeKind.CANCEL
            else:
                kind = ChangeKind.ADD if intent.side == Side.SELL else ChangeKind.TRADE
            rows.append(LevelChange(intent.tick, kind, before, after))
        before = after
    book.check_invariants()
    fills = tuple(
        TimedFill(event.tick, float(event.quantity)) for event in book.events
        if event.kind == EventKind.FILL and event.counterparty_order_id == probe.order_id
    )
    if sum(fill.lots for fill in fills) > quote_lots:
        raise InvariantViolation("FIFO outcome exceeds the quote size")
    return _Replay(opening_lots, tuple(rows), fills)


@dataclass(slots=True)
class _Scores:
    probes: int = 0
    fifo_fills: int = 0
    model_any_fills: int = 0
    indeterminate: int = 0
    quantity_indeterminate: int = 0
    timing_indeterminate: int = 0
    zero_vs_positive: int = 0
    timing_pairs: int = 0
    truth_lots: float = 0.0
    estimated_lots: float = 0.0
    probability_error: float = 0.0
    lot_error: float = 0.0
    absolute_lot_error: float = 0.0
    time_error: float = 0.0
    absolute_time_error: float = 0.0

    def add(
        self, fifo: tuple[TimedFill, ...], *, lots: float, probability: float,
        first_us: float | None, estimate: DepthEstimate,
    ) -> None:
        truth = sum(fill.lots for fill in fifo)
        delta = lots - truth
        predicted_fill = probability >= ANY_FILL_THRESHOLD
        self.probes += 1
        self.fifo_fills += bool(fifo)
        self.model_any_fills += predicted_fill
        self.indeterminate += estimate.indeterminate
        self.quantity_indeterminate += estimate.minimum_lots != estimate.maximum_lots
        self.timing_indeterminate += (
            estimate.earliest_fill_us is not None
            and estimate.latest_first_fill_us - estimate.earliest_fill_us >= MATERIAL_TIME_US
        )
        self.zero_vs_positive += estimate.minimum_lots == 0 < estimate.maximum_lots
        self.truth_lots += truth
        self.estimated_lots += lots
        self.probability_error += (probability - bool(fifo)) ** 2
        self.lot_error += delta
        self.absolute_lot_error += abs(delta)
        if fifo and predicted_fill and first_us is not None:
            difference = first_us - fifo[0].tick_us
            self.timing_pairs += 1
            self.time_error += difference
            self.absolute_time_error += abs(difference)

    def report(self) -> dict:
        count, pairs = self.probes, self.timing_pairs
        return {
            "probes": count,
            "fifo_any_fills": self.fifo_fills,
            "predicted_any_fills": self.model_any_fills,
            "mean_fifo_lots": self.truth_lots / count if count else None,
            "mean_estimated_lots": self.estimated_lots / count if count else None,
            "brier_any_fill": self.probability_error / count if count else None,
            "signed_quantity_error_lots": self.lot_error / count if count else None,
            "absolute_quantity_error_lots": self.absolute_lot_error / count if count else None,
            "timing_pair_count": pairs,
            "fifo_no_fill_censored": count - self.fifo_fills,
            "estimate_no_fill_given_fifo_fill": self.fifo_fills - pairs,
            "signed_first_fill_error_us": self.time_error / pairs if pairs else None,
            "absolute_first_fill_error_us": self.absolute_time_error / pairs if pairs else None,
            "indeterminate_count": self.indeterminate,
            "indeterminate_frequency": self.indeterminate / count if count else None,
            "quantity_indeterminate_count": self.quantity_indeterminate,
            "timing_indeterminate_count": self.timing_indeterminate,
            "zero_vs_positive_fill_count": self.zero_vs_positive,
        }


def _json_rows(rows: tuple[LevelChange, ...]) -> list[dict]:
    return [{**asdict(row), "kind": row.kind.value} for row in rows]


def audit_resolution(
    seed: int = HELD_OUT_SEED, probes: int = MAX_PROBES, *, snapshot_us: int = SNAPSHOT_US,
) -> dict:
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    if type(probes) is not int or not 1 <= probes <= MAX_PROBES:
        raise ValueError(f"probes must be between 1 and {MAX_PROBES}")
    if type(snapshot_us) is not int or not 1 <= snapshot_us <= AUDIT_END_US:
        raise ValueError(f"snapshot spacing must be between 1 and {AUDIT_END_US} microseconds")
    block_count = min(probes, SEED_BLOCKS)
    block_size, remainder = divmod(probes, block_count)
    blocks = [
        {
            "seed_block": block,
            "derived_workload_seed": int.from_bytes(
                sha256(f"resolution-audit-{FORMAT_VERSION}:{seed}:{block}".encode("ascii")).digest()[:8]
            ),
            "probes": block_size + (block < remainder),
        }
        for block in range(block_count)
    ]
    episodes = (
        (block["seed_block"], episode)
        for block in blocks
        for episode in _episodes(block["derived_workload_seed"], block["probes"])
    )
    stream_hash = sha256()
    estimates = {
        view: {group: {"expected": _Scores(), "conservative": _Scores()} for group in (0, *PROBE_SIZES)}
        for view in View
    }
    pairs = {}
    tail_censored = Counter()
    replays_checked = 0
    for index, (block, episode) in enumerate(episodes):
        quote_lots = PROBE_SIZES[index % len(PROBE_SIZES)]
        arrival_us = LATENCIES_US[(index // len(PROBE_SIZES)) % len(LATENCIES_US)]
        replay = _replay(episode, arrival_us, quote_lots)
        replays_checked += 1
        source = {"seed_block": block, "episode": asdict(episode), "arrival_us": arrival_us, "quote_lots": quote_lots}
        stream_hash.update(json.dumps(source, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n")
        new_example = quote_lots not in pairs
        if new_example:
            pairs[quote_lots] = {
                "probe_id": episode.probe_id,
                "seed_block": block,
                "arrival_us": arrival_us,
                "quote_lots": quote_lots,
                "opening_lots": replay.opening_lots,
                "fifo_fills": [asdict(fill) for fill in replay.fills],
                "views": {},
            }
        for view in View:
            rows = project_depth(
                replay.rows, view, opening_lots=replay.opening_lots,
                start_us=arrival_us, end_us=AUDIT_END_US, snapshot_us=snapshot_us,
            )
            outcome = estimate_depth(rows, view, opening_lots=replay.opening_lots, quote_lots=quote_lots)
            if view == View.SNAPSHOTS and replay.fills and replay.fills[0].tick_us > rows[-1].tick_us:
                tail_censored[0] += 1
                tail_censored[quote_lots] += 1
            for group in (0, quote_lots):
                models = estimates[view][group]
                models["expected"].add(
                    replay.fills, lots=outcome.expected_lots, probability=outcome.fill_probability,
                    first_us=outcome.conditional_first_fill_us, estimate=outcome,
                )
                pessimistic_fills = outcome.conservative_timed_fills
                models["conservative"].add(
                    replay.fills, lots=outcome.minimum_lots, probability=float(bool(pessimistic_fills)),
                    first_us=pessimistic_fills[0].tick_us if pessimistic_fills else None,
                    estimate=outcome,
                )
            if new_example:
                evidence = asdict(outcome)
                evidence["timed_fills"] = list(evidence["timed_fills"])
                evidence["conservative_timed_fills"] = list(evidence["conservative_timed_fills"])
                pairs[quote_lots]["views"][view.value] = {
                    "rows": _json_rows(rows),
                    "estimate": evidence,
                }

    if replays_checked != probes:
        raise InvariantViolation("held-out replay count differs from the requested probe count")
    return {
        "verification": {
            "canonical_replays_checked": replays_checked,
            "quote_estimates_checked": sum(groups[0]["expected"].probes for groups in estimates.values()),
            "overfills": 0,
        },
        "manifest": {
            "format_version": FORMAT_VERSION,
            "seed": seed,
            "seed_blocks": blocks,
            "probes_per_view": probes,
            "probe_sizes_lots": list(PROBE_SIZES),
            "arrival_us": list(LATENCIES_US),
            "same_tick_priority": "background_before_probe",
            "end_us": AUDIT_END_US,
            "snapshot_us": snapshot_us,
            "snapshot_grid": "synchronized_at_placement_then_regular_spacing",
            "snapshot_timing": "interval_support_midpoint_point_estimate_close_time_accounting",
            "snapshot_churn_cap_lots": SNAPSHOT_CHURN_LOTS,
            "cancel_position_weights": [0, 0.5, 1],
            "unknown_trade_shares": [0, 0.5, 1],
            "timing_threshold": ANY_FILL_THRESHOLD,
            "material_time_difference_us": MATERIAL_TIME_US,
            "scenario_stream_sha256": stream_hash.hexdigest(),
        },
        "views": {
            view.value: {
                "overall": {model: score.report() for model, score in groups[0].items()},
                "by_quote_lots": {
                    str(size): {model: score.report() for model, score in groups[size].items()}
                    for size in PROBE_SIZES
                },
                "fifo_first_fills_after_last_sample": tail_censored[0] if view == View.SNAPSHOTS else 0,
                "fifo_first_fills_after_last_sample_by_quote_lots": {
                    str(size): tail_censored[size] if view == View.SNAPSHOTS else 0 for size in PROBE_SIZES
                },
            }
            for view, groups in estimates.items()
        },
        "paired_examples": list(pairs.values()),
    }


def main() -> None:
    from .__main__ import _write_evidence

    parser = argparse.ArgumentParser(description="Audit FIFO fills as public depth data becomes coarser.")
    parser.add_argument("--seed", type=int, default=HELD_OUT_SEED)
    parser.add_argument("--probes", type=int, default=MAX_PROBES)
    parser.add_argument("--snapshot-us", type=int, default=SNAPSHOT_US)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        report = audit_resolution(args.seed, args.probes, snapshot_us=args.snapshot_us)
        if args.output is not None:
            _write_evidence(args.output, report)
    except (ValueError, OSError, InvariantViolation) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
