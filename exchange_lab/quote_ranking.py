"""Rank paired static quote policies on held-out synthetic sessions."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from itertools import combinations
import json
from math import fsum, isfinite
from pathlib import Path
from random import Random

from .book import CancelIntent, EventKind, Intent, InvariantViolation, OrderBook, OrderIntent, Side
from .market import _hash_record, replay
from .queue_audit import ChangeKind, LevelChange, PROBE_LOTS
from .resolution_audit import SNAPSHOT_US, View, estimate_depth, project_depth


FORMAT_VERSION = 1
FIRST_HELD_OUT_SEED = 30_001
HELD_OUT_SESSIONS = 30
ROUNDS_PER_SESSION = 12
ROUND_US = 1_500
ANCHOR_PRICE = 100
OFFSETS = (1, 2, 3)
QUOTE_LOTS = PROBE_LOTS
OPENING_INVENTORY = 0
UNITS_PER_TICK_LOT = 2
FEE_UNITS_PER_LOT = 1
TIE_TOLERANCE = 1e-9
OWNER = "quoting-policy"
BASELINE = "canonical_fifo"

LevelKey = tuple[Side, int]


@dataclass(frozen=True, slots=True)
class _Round:
    opens_us: int
    closes_us: int
    opening: tuple[Intent, ...]
    active: tuple[Intent, ...]
    cleanup: tuple[Intent, ...]


@dataclass(frozen=True, slots=True)
class _Session:
    seed: int
    closing_mark: int
    rounds: tuple[_Round, ...]
    background: tuple[Intent, ...]


@dataclass(frozen=True, slots=True)
class _Quote:
    submit: OrderIntent
    closes_us: int
    round_number: int


@dataclass(frozen=True, slots=True)
class _Fill:
    order_id: str
    tick_us: int
    lots: int | float


@dataclass(frozen=True, slots=True)
class _ObservedRound:
    opening_lots: dict[LevelKey, int]
    rows: dict[LevelKey, tuple[LevelChange, ...]]


def _price(side: Side, offset: int) -> int:
    return ANCHOR_PRICE - offset if side is Side.BUY else ANCHOR_PRICE + offset


def _session(seed: int) -> _Session:
    random = Random(f"quote-ranking:{FORMAT_VERSION}:{seed}")
    closing_mark = ANCHOR_PRICE + random.choice((-4, -2, 0, 2, 4))
    rounds = []
    for number in range(ROUNDS_PER_SESSION):
        start = number * ROUND_US
        opens_us, closes_us = start + 100, start + 1_100
        opening, active, cleanup = [], [], []
        for side in Side:
            for offset in OFFSETS:
                prefix = f"depth-{number}-{side.value}-{offset}"
                old, second, later = (f"{prefix}-{suffix}" for suffix in ("old", "second", "later"))
                price = _price(side, offset)
                for order_id in (old, second):
                    opening.append(OrderIntent(start, "depth", order_id, side, price, random.randint(1, 4)))
                active.append(OrderIntent(start + 180, "depth", later, side, price, random.randint(1, 4)))
                active.append(CancelIntent(start + 320, "depth", random.choice((old, second, later))))
                for order_id in (old, second, later):
                    cleanup.append(CancelIntent(closes_us, "depth", order_id))

        sweeps = ((400, Side.BUY), (465, Side.SELL), (820, Side.BUY), (915, Side.SELL), (1_080, random.choice(tuple(Side))))
        for step, (at, side) in enumerate(sweeps):
            distance = random.choice(OFFSETS)
            order_id = f"sweep-{number}-{step}"
            active.append(OrderIntent(start + at, "sweeper", order_id, side, _price(side.opposite, distance), random.randint(1, 15)))
            # Removing any remainder keeps the precommitted sweeps from acting as new background quotes.
            active.append(CancelIntent(start + at, "sweeper", order_id))
        rounds.append(_Round(opens_us, closes_us, tuple(opening), tuple(sorted(active, key=lambda row: row.tick)), tuple(cleanup)))
    return _Session(seed, closing_mark, tuple(rounds), tuple(row for window in rounds for row in (*window.opening, *window.active, *window.cleanup)))


def _frozen_observations(session: _Session) -> tuple[_ObservedRound, ...]:
    book = OrderBook()
    keys = tuple((side, _price(side, offset)) for side in Side for offset in OFFSETS)

    def depth() -> dict[LevelKey, int]:
        snapshot = book.snapshot()
        quantities = dict.fromkeys(keys, 0)
        for order in (*snapshot.bids, *snapshot.asks):
            key = order.side, order.price
            if key in quantities:
                quantities[key] += order.remaining
        return quantities

    observations = []
    for window in session.rounds:
        for intent in window.opening:
            book.apply(intent)
        before = opening_depth = depth()
        rows: dict[LevelKey, list[LevelChange]] = defaultdict(list)
        for intent in window.active:
            book.apply(intent)
            after = depth()
            for key, old in before.items():
                new = after[key]
                if old != new:
                    kind = ChangeKind.CANCEL
                    if isinstance(intent, OrderIntent):
                        kind = ChangeKind.ADD if key[0] is intent.side else ChangeKind.TRADE
                    rows[key].append(LevelChange(intent.tick, kind, old, new))
            before = after
        observations.append(_ObservedRound(opening_depth, {key: tuple(rows[key]) for key in keys}))
        for intent in window.cleanup:
            book.apply(intent)
        state = book.snapshot()
        if state.bids or state.asks:
            raise InvariantViolation("background round cleanup left resting orders")
    book.check_invariants()
    return tuple(observations)


def _quotes(session: _Session, offset: int) -> tuple[_Quote, ...]:
    return tuple(
        _Quote(
            OrderIntent(window.opens_us, OWNER, f"quote-{number}-{side.value}", side, _price(side, offset), QUOTE_LOTS),
            window.closes_us, number,
        )
        for number, window in enumerate(session.rounds) for side in Side
    )


def _ledger(quotes: tuple[_Quote, ...], fills: list[_Fill], mark: int, closes_us: int) -> dict:
    by_id = {quote.submit.order_id: quote for quote in quotes}
    lots_by_order: dict[str, list[int | float]] = defaultdict(list)
    bought, sold, signed_cash = [], [], []
    by_tick: dict[int, list[int | float]] = defaultdict(list)
    exact = all(type(fill.lots) is int for fill in fills)
    total = sum if exact else fsum
    for fill in fills:
        quote = by_id[fill.order_id]
        order = quote.submit
        if not order.tick <= fill.tick_us <= quote.closes_us or not isfinite(fill.lots) or fill.lots <= 0:
            raise InvariantViolation("quote fill falls outside its size or lifetime")
        lots_by_order[fill.order_id].append(fill.lots)
        if order.side is Side.BUY:
            bought.append(fill.lots)
            signed = fill.lots
        else:
            sold.append(fill.lots)
            signed = -fill.lots
        signed_cash.append(-UNITS_PER_TICK_LOT * order.price * signed)
        by_tick[fill.tick_us].append(signed)
    if any(total(lots) > QUOTE_LOTS + TIE_TOLERANCE for lots in lots_by_order.values()):
        raise InvariantViolation("quote fill exceeds its submitted size")

    buys, sells = total(bought), total(sold)
    position = OPENING_INVENTORY
    peak = abs(position)
    position_integral = 0
    previous_tick = 0
    for tick, changes in sorted(by_tick.items()):
        position_integral += abs(position) * (tick - previous_tick)
        position += total(changes)
        peak = max(peak, abs(position))
        previous_tick = tick
    position_integral += abs(position) * (closes_us - previous_tick)
    ending_position = OPENING_INVENTORY + buys - sells
    if abs(position - ending_position) > TIE_TOLERANCE:
        raise InvariantViolation("timed fills do not reconcile with closing inventory")

    cash = total(signed_cash)
    fees = FEE_UNITS_PER_LOT * (buys + sells)
    gross_pnl = cash + UNITS_PER_TICK_LOT * mark * (ending_position - OPENING_INVENTORY)
    return {
        "quoted_lots": len(quotes) * QUOTE_LOTS,
        "bought_lots": buys,
        "sold_lots": sells,
        "cash_before_fees_half_tick_lots": cash,
        "fees_half_tick_lots": fees,
        "gross_pnl_half_tick_lots": gross_pnl,
        "net_pnl_half_tick_lots": gross_pnl - fees,
        "closing_inventory_lots": ending_position,
        "peak_abs_inventory_lots": peak,
        "time_weighted_abs_inventory_lot_us": position_integral,
    }


def _canonical(session: _Session, quotes: tuple[_Quote, ...]) -> tuple[dict, dict]:
    policy_orders = tuple(quote.submit for quote in quotes) + tuple(
        CancelIntent(quote.closes_us, OWNER, quote.submit.order_id) for quote in quotes
    )
    market = replay((*session.background, *policy_orders))
    if not {quote.submit.order_id for quote in quotes}.issubset(market.snapshot.accepted_order_ids):
        raise InvariantViolation("canonical replay rejected a scheduled quote")
    fills = []
    for event in market.events:
        if event.kind is EventKind.FILL:
            if event.owner == OWNER:
                raise InvariantViolation("a static quote unexpectedly took liquidity")
            if event.counterparty == OWNER:
                fills.append(_Fill(event.counterparty_order_id, event.tick, event.quantity))
    report = _ledger(quotes, fills, session.closing_mark, session.rounds[-1].closes_us)
    account = next(row for row in market.snapshot.accounts if row.owner == OWNER)
    fees = FEE_UNITS_PER_LOT * sum(fill.lots for fill in fills)
    net = (account.cash + account.position * session.closing_mark) * UNITS_PER_TICK_LOT - fees
    if (
        report["cash_before_fees_half_tick_lots"] != account.cash * UNITS_PER_TICK_LOT
        or report["closing_inventory_lots"] != account.position
        or report["fees_half_tick_lots"] != fees
        or report["net_pnl_half_tick_lots"] != net
    ):
        raise InvariantViolation("quote ledger differs from the canonical account")
    if any(row.owner == OWNER for row in (*market.snapshot.bids, *market.snapshot.asks)):
        raise InvariantViolation("policy left a quote open at the session close")
    return report, {"canonical_event_sha256": market.event_hash, "canonical_book_sha256": market.state_hash}


def _frozen(session: _Session, observations: tuple[_ObservedRound, ...], quotes: tuple[_Quote, ...]) -> dict:
    outcomes = {}
    for view in View:
        conservative, expected = [], []
        indeterminate_ids = set()
        possible_lots = 0
        for quote in quotes:
            observed = observations[quote.round_number]
            order = quote.submit
            key = order.side, order.price
            opening = observed.opening_lots[key]
            visible = project_depth(
                observed.rows[key], view, opening_lots=opening, start_us=order.tick,
                end_us=quote.closes_us, snapshot_us=SNAPSHOT_US,
            )
            estimate = estimate_depth(visible, view, opening_lots=opening, quote_lots=order.quantity, quote_in_depth=False)
            if estimate.indeterminate:
                indeterminate_ids.add(order.order_id)
            possible_lots += estimate.maximum_lots
            for fill in estimate.conservative_timed_fills:
                if fill.lots != int(fill.lots):
                    raise InvariantViolation("conservative witness returned fractional execution")
                conservative.append(_Fill(order.order_id, fill.tick_us, int(fill.lots)))
            expected.extend(_Fill(order.order_id, fill.tick_us, fill.lots) for fill in estimate.timed_fills)

        for model, fills in (("conservative", conservative), ("expected", expected)):
            report = _ledger(quotes, fills, session.closing_mark, session.rounds[-1].closes_us)
            sensitivity = _ledger(
                quotes, [fill for fill in fills if fill.order_id not in indeterminate_ids],
                session.closing_mark, session.rounds[-1].closes_us,
            )
            outcomes[f"{view.value}_{model}"] = {
                **report, "indeterminate_quotes": len(indeterminate_ids), "maximum_feasible_filled_lots": possible_lots,
                "zero_credit_net_pnl_half_tick_lots": sensitivity["net_pnl_half_tick_lots"],
            }
    return outcomes


def _rank(scores: dict[int, int | float]) -> dict:
    ordered = sorted(scores, key=lambda offset: (-scores[offset], offset))
    groups: list[list[int]] = []
    for offset in ordered:
        if not groups or scores[groups[-1][0]] - scores[offset] > TIE_TOLERANCE:
            groups.append([offset])
        else:
            groups[-1].append(offset)
    for group in groups:
        group.sort()
    return {
        "ordered_offsets": [offset for group in groups for offset in group],
        "rank_groups": groups,
        "co_winner_offsets": groups[0],
        "chosen_offset": groups[0][0],
    }


def _sign(number: int | float) -> int:
    if abs(number) <= TIE_TOLERANCE:
        return 0
    return 1 if number > 0 else -1


def _gaps(scores: dict[int, int | float]) -> dict:
    return {f"{left}_minus_{right}": scores[left] - scores[right] for left, right in combinations(OFFSETS, 2)}


def _rank_changes(ranking: dict, gaps: dict, baseline: dict, baseline_gaps: dict) -> dict:
    return {
        "co_winner_set_changed": ranking["co_winner_offsets"] != baseline["co_winner_offsets"],
        "strict_winner_flip": not set(ranking["co_winner_offsets"]).intersection(baseline["co_winner_offsets"]),
        "chosen_winner_flipped": ranking["chosen_offset"] != baseline["chosen_offset"],
        "rank_order_changed": ranking["ordered_offsets"] != baseline["ordered_offsets"],
        "pairwise_strict_rank_reversals": sum(_sign(gaps[key]) * _sign(value) < 0 for key, value in baseline_gaps.items()),
    }


def _pair_session(seed: int) -> dict:
    session = _session(seed)
    observations = _frozen_observations(session)
    arms: dict[str, dict[int, dict]] = defaultdict(dict)
    hashes = {}
    for offset in OFFSETS:
        quotes = _quotes(session, offset)
        canonical, proof = _canonical(session, quotes)
        arms[BASELINE][offset] = {**canonical, "indeterminate_quotes": 0}
        hashes[str(offset)] = proof
        for arm, row in _frozen(session, observations, quotes).items():
            arms[arm][offset] = row
    pnl = "net_pnl_half_tick_lots"
    baseline_scores = {offset: row[pnl] for offset, row in arms[BASELINE].items()}
    baseline_rank, baseline_gaps = _rank(baseline_scores), _gaps(baseline_scores)
    results = {}
    for arm, policies in arms.items():
        scores = {offset: row[pnl] for offset, row in policies.items()}
        zero_credit = {offset: row.get("zero_credit_net_pnl_half_tick_lots", row[pnl]) for offset, row in policies.items()}
        ranking, gaps = _rank(scores), _gaps(scores)
        sensitivity_rank, sensitivity_gaps = _rank(zero_credit), _gaps(zero_credit)
        results[arm] = {
            "policies": {
                str(offset): {**row, "paired_net_pnl_delta_vs_fifo_half_tick_lots": row[pnl] - baseline_scores[offset]}
                for offset, row in policies.items()
            },
            "ranking": ranking,
            "pairwise_net_pnl_gaps_half_tick_lots": gaps,
            "rank_changes_vs_fifo": _rank_changes(ranking, gaps, baseline_rank, baseline_gaps),
            "zero_credit_ranking": sensitivity_rank,
            "zero_credit_rank_changes_vs_primary": _rank_changes(sensitivity_rank, sensitivity_gaps, ranking, gaps),
        }
    return {
        "seed": seed,
        "closing_mark_ticks": session.closing_mark,
        "background_sha256": _hash_record([asdict(row) for row in session.background]),
        "canonical_evidence_by_offset": hashes,
        "runs": results,
    }


def _summarize(runs: list[dict]) -> dict:
    def totals(key: str) -> dict:
        return {field: sum(row[key][field] for row in runs) for field in runs[0][key]}

    by_policy = {}
    for offset in OFFSETS:
        rows = [row["policies"][str(offset)] for row in runs]
        deltas = [row["paired_net_pnl_delta_vs_fifo_half_tick_lots"] for row in rows]
        by_policy[str(offset)] = {
            "total_net_pnl_half_tick_lots": fsum(row["net_pnl_half_tick_lots"] for row in rows),
            "mean_paired_net_pnl_delta_vs_fifo_half_tick_lots": fsum(deltas) / len(rows),
            "paired_delta_positive_sessions": sum(_sign(value) > 0 for value in deltas),
            "paired_delta_tied_sessions": sum(_sign(value) == 0 for value in deltas),
            "paired_delta_negative_sessions": sum(_sign(value) < 0 for value in deltas),
            "total_filled_lots": fsum(row["bought_lots"] + row["sold_lots"] for row in rows),
            "mean_peak_abs_inventory_lots": fsum(row["peak_abs_inventory_lots"] for row in rows) / len(rows),
            "mean_time_weighted_abs_inventory_lot_us": fsum(row["time_weighted_abs_inventory_lot_us"] for row in rows) / len(rows),
            "indeterminate_quotes": sum(row["indeterminate_quotes"] for row in rows),
        }
    return {
        "policies": by_policy,
        "mean_pairwise_net_pnl_gaps_half_tick_lots": {
            pair: fsum(row["pairwise_net_pnl_gaps_half_tick_lots"][pair] for row in runs) / len(runs)
            for pair in runs[0]["pairwise_net_pnl_gaps_half_tick_lots"]
        },
        "chosen_winner_sessions": dict(Counter(str(row["ranking"]["chosen_offset"]) for row in runs)),
        "co_winner_sessions": dict(Counter(str(offset) for row in runs for offset in row["ranking"]["co_winner_offsets"])),
        "sessions_without_indeterminate_quotes": sum(
            all(policy["indeterminate_quotes"] == 0 for policy in row["policies"].values()) for row in runs
        ),
        "rank_changes_vs_fifo": totals("rank_changes_vs_fifo"),
        "zero_credit_chosen_winner_sessions": dict(Counter(str(row["zero_credit_ranking"]["chosen_offset"]) for row in runs)),
        "zero_credit_co_winner_sessions": dict(Counter(
            str(offset) for row in runs for offset in row["zero_credit_ranking"]["co_winner_offsets"]
        )),
        "zero_credit_rank_changes_vs_primary": totals("zero_credit_rank_changes_vs_primary"),
    }


def rank_quotes(sessions: int = HELD_OUT_SESSIONS) -> dict:
    """Replay a fixed held-out seed range and score every policy on paired inputs."""
    if type(sessions) is not int or not 1 <= sessions <= HELD_OUT_SESSIONS:
        raise ValueError(f"sessions must be between 1 and {HELD_OUT_SESSIONS}")
    trials = [_pair_session(seed) for seed in range(FIRST_HELD_OUT_SEED, FIRST_HELD_OUT_SEED + sessions)]
    return {
        "manifest": {
            "format_version": FORMAT_VERSION, "first_held_out_seed": FIRST_HELD_OUT_SEED, "sessions": sessions,
            "rounds_per_session": ROUNDS_PER_SESSION, "quote_offsets_ticks": list(OFFSETS), "anchor_ticks": ANCHOR_PRICE,
            "lots_per_quote": QUOTE_LOTS, "opening_inventory_lots": OPENING_INVENTORY,
            "half_tick_lots_per_tick_lot": UNITS_PER_TICK_LOT, "fee_half_tick_lots_per_filled_lot": FEE_UNITS_PER_LOT,
            "snapshot_interval_us": SNAPSHOT_US, "tie_tolerance_half_tick_lots": TIE_TOLERANCE,
            "tie_break": "smallest_offset", "primary_indeterminate_treatment": "use_the_model_timed_fill_estimate",
            "sensitivity_indeterminate_treatment": "zero_credit_per_indeterminate_quote",
            "background_sha256": _hash_record([trial["background_sha256"] for trial in trials]),
        },
        "summary": {arm: _summarize([trial["runs"][arm] for trial in trials]) for arm in trials[0]["runs"]},
        "sessions": trials,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare paired static quote policy rankings on synthetic sessions.")
    parser.add_argument("--sessions", type=int, default=HELD_OUT_SESSIONS)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        report = rank_quotes(args.sessions)
        if args.output is not None:
            from .__main__ import _write_evidence

            _write_evidence(args.output, report)
    except (InvariantViolation, OSError, ValueError) as error:
        parser.error(str(error))
    overview = {key: report[key] for key in ("manifest", "summary")}
    print(json.dumps(overview, indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
