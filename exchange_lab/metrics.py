"""Independent measures for exchange execution and observed-feed security."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from .book import EventKind, Side
from .market import MarketResult
from .scenarios import FeedDelivery, FaultObservation, Observation, TIMELY_TICKS


REFERENCE_PRICE = 100


@dataclass
class _Participant:
    submitted_orders: int = 0
    submitted_lots: int = 0
    fills: int = 0
    filled_lots: int = 0
    inventory: int = 0
    peak_abs_inventory: int = 0
    cash: int = 0
    slippage: int = 0
    high_water: int = 0
    max_drawdown: int = 0

    def fill(self, position_change: int, price: int) -> None:
        self.fills += 1
        self.filled_lots += abs(position_change)
        self.inventory += position_change
        self.cash -= position_change * price
        self.slippage += (price - REFERENCE_PRICE) * position_change

    @property
    def pnl(self) -> int:
        return self.cash + self.inventory * REFERENCE_PRICE

    def mark(self) -> None:
        self.peak_abs_inventory = max(self.peak_abs_inventory, abs(self.inventory))
        self.high_water = max(self.high_water, self.pnl)
        self.max_drawdown = max(self.max_drawdown, self.high_water - self.pnl)

    def report(self) -> dict:
        return {
            "submitted_orders": self.submitted_orders,
            "submitted_lots": self.submitted_lots,
            "fills": self.fills,
            "filled_lots": self.filled_lots,
            "fill_rate": _ratio(self.filled_lots, self.submitted_lots),
            "inventory": self.inventory,
            "peak_abs_inventory": self.peak_abs_inventory,
            "cash": self.cash,
            "pnl": self.pnl,
            "max_drawdown": self.max_drawdown,
            "avg_slippage_ticks": _ratio(self.slippage, self.filled_lots),
        }


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def market_metrics(market: MarketResult) -> tuple[dict, dict, dict[str, int]]:
    participants: dict[str, _Participant] = {}
    rejected: Counter[str] = Counter()
    for event in market.events:
        if event.kind == EventKind.ACCEPTED:
            participant = participants.setdefault(event.owner, _Participant())
            participant.submitted_orders += 1
            participant.submitted_lots += event.quantity
        elif event.kind == EventKind.FILL:
            aggressor, resting = participants[event.owner], participants[event.counterparty]
            quantity = event.quantity if event.side == Side.BUY else -event.quantity
            aggressor.fill(quantity, event.price)
            resting.fill(-quantity, event.price)
            aggressor.mark()
            if aggressor is not resting:
                resting.mark()
        elif event.kind == EventKind.REJECTED:
            rejected[event.reason] += 1
            if event.owner:
                participants.setdefault(event.owner, _Participant())
    return ({
        "canonical_events": len(market.events),
        "trades": market.trade_count,
        "executed_lots": market.executed_lots,
        "state_hash": market.state_hash,
        "event_hash": market.event_hash,
        "reference_price": REFERENCE_PRICE,
    }, {owner: row.report() for owner, row in sorted(participants.items())}, dict(sorted(rejected.items())))


def _percentiles(values: list[int]) -> dict[str, int | None]:
    values.sort()
    return {
        f"p{percentile}": values[(percentile * len(values) + 99) // 100 - 1] if values else None
        for percentile in (50, 95, 99)
    }


def security_metrics(
    market: MarketResult,
    deliveries: tuple[FeedDelivery, ...],
    observation: Observation,
    truth: tuple[FaultObservation, ...],
    rejections: dict[str, int],
) -> dict:
    """Score source-sequence and signal pairs without using labels in the monitor."""
    expected = {(row.sequence, row.signal): row.start_tick for row in truth}
    alert_times = {}
    for alert in observation.alerts:
        alert_times.setdefault((alert.sequence, alert.signal), alert.tick)
    true_alerts = expected.keys() & alert_times.keys()
    detection_delays = [alert_times[key] - expected[key] for key in true_alerts]
    alert_count = len(alert_times)

    received: Counter[int] = Counter()
    usable_ticks = {}
    for delivery in observation.forwarded:
        sequence = delivery.sequence
        received[sequence] += 1
        canonical = market.events[sequence - 1]
        if delivery.event == canonical and delivery.source_tick == canonical.tick:
            usable_ticks.setdefault(sequence, delivery.delivery_tick)
    latencies = [tick - market.events[sequence - 1].tick for sequence, tick in usable_ticks.items()]
    timely_count = sum(latency <= TIMELY_TICKS for latency in latencies)
    recovery_ticks = None
    if truth:
        settled_tick = max(row.settled_tick for row in truth)
        affected = {row.sequence for row in truth}
        next_timely_tick = min((
            tick for sequence, tick in usable_ticks.items()
            if sequence not in affected and tick > settled_tick
            and tick - market.events[sequence - 1].tick <= TIMELY_TICKS
        ), default=None)
        if next_timely_tick is not None:
            recovery_ticks = next_timely_tick - settled_tick

    canonical_count = len(market.events)
    return {
        "invariant_violations": 0,
        "rejections": sum(rejections.values()),
        "rejections_by_reason": rejections.copy(),
        "invalid_messages_rejected": (
            sum(row.event is None for row in deliveries)
            - sum(row.event is None for row in observation.forwarded)
        ),
        "expected_fault_units": len(expected),
        "true_positives": len(true_alerts),
        "false_alerts": alert_count - len(true_alerts),
        "false_negatives": len(expected) - len(true_alerts),
        "precision": _ratio(len(true_alerts), alert_count),
        "recall": _ratio(len(true_alerts), len(expected)),
        "alert_events": len(observation.alerts),
        "detection_delay_ticks": _percentiles(detection_delays),
        "delivered_events": len(deliveries),
        "forwarded_events": len(observation.forwarded),
        "filtered_events": len(deliveries) - len(observation.forwarded),
        "duplicate_deliveries": len(deliveries) - len({row.sequence for row in deliveries}),
        "duplicates_forwarded": len(observation.forwarded) - len(received),
        "unavailable_sequences": canonical_count - len(usable_ticks),
        "availability": _ratio(len(usable_ticks), canonical_count),
        "timely_availability": _ratio(timely_count, canonical_count),
        "delivery_latency_ticks": _percentiles(latencies),
        "recovery_ticks": recovery_ticks,
    }
