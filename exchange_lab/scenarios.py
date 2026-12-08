"""Bounded scenario schedules for the local synthetic feed."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import re
from typing import Protocol, runtime_checkable

from .book import Event, EventKind


MAX_FAULTS = 32
MAX_DELAY_TICKS = 64
MAX_DEGRADATION_EVENTS = 16
MAX_SOURCE_SEQUENCE = 1_000_000
TIMELY_TICKS = 2
_SCENARIO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


class FaultKind(str, Enum):
    DELAY = "delay"
    DROP = "drop"
    REORDER = "reorder"
    STALE = "stale"
    DEGRADATION = "degradation"
    DUPLICATE = "duplicate"
    INVALID = "invalid"
    INTEGRITY = "integrity"


class SignalKind(str, Enum):
    TIMING = "timing"
    DUPLICATE = "duplicate"
    INVALID = "invalid"
    INTEGRITY = "integrity"


_TIMED_FAULTS = {FaultKind.DELAY, FaultKind.STALE, FaultKind.DEGRADATION}
_FAULT_SIGNAL = {
    FaultKind.DUPLICATE: SignalKind.DUPLICATE,
    FaultKind.INVALID: SignalKind.INVALID,
    FaultKind.INTEGRITY: SignalKind.INTEGRITY,
}


@dataclass(frozen=True, slots=True)
class Fault:
    kind: FaultKind
    sequence: int
    ticks: int = 0
    count: int = 1
    label: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, FaultKind):
            raise ValueError("unknown fault kind")
        if type(self.sequence) is not int or not 1 <= self.sequence <= MAX_SOURCE_SEQUENCE:
            raise ValueError("fault sequence is outside the supported range")
        if type(self.ticks) is not int or type(self.count) is not int:
            raise ValueError("fault ticks and count must be integers")
        if self.kind in _TIMED_FAULTS:
            if not 1 <= self.ticks <= MAX_DELAY_TICKS:
                raise ValueError(f"timed faults require 1 to {MAX_DELAY_TICKS} ticks")
        elif self.ticks:
            raise ValueError("ticks apply only to delay, stale, and degradation")
        if self.kind == FaultKind.DEGRADATION:
            if not 2 <= self.count <= MAX_DEGRADATION_EVENTS:
                raise ValueError(f"degradation requires 2 to {MAX_DEGRADATION_EVENTS} events")
        elif self.count != 1:
            raise ValueError("count applies only to degradation")
        if self.kind == FaultKind.INTEGRITY:
            if self.label != "quantity_mismatch":
                raise ValueError("integrity fixture requires the quantity_mismatch label")
        elif self.label is not None:
            raise ValueError("label applies only to integrity fixtures")

    @classmethod
    def from_dict(cls, data: object) -> Fault:
        if type(data) is not dict or not {"kind", "sequence"} <= data.keys():
            raise ValueError("fault must be an object with kind and sequence")
        if data.keys() - {"kind", "sequence", "ticks", "count", "label"}:
            raise ValueError("unexpected fault field")
        try:
            kind = FaultKind(data["kind"])
        except ValueError:
            raise ValueError("unknown fault kind") from None
        return cls(kind, data["sequence"], data.get("ticks", 0), data.get("count", 1), data.get("label"))

    def to_dict(self) -> dict:
        record = {"kind": self.kind.value, "sequence": self.sequence}
        if self.kind in _TIMED_FAULTS:
            record["ticks"] = self.ticks
        if self.kind == FaultKind.DEGRADATION:
            record["count"] = self.count
        if self.label is not None:
            record["label"] = self.label
        return record


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str = "none"
    faults: tuple[Fault, ...] = ()

    def __post_init__(self) -> None:
        if type(self.name) is not str or not _SCENARIO_NAME.fullmatch(self.name):
            raise ValueError("scenario name must be a 1 to 64 character identifier")
        if type(self.faults) is not tuple or len(self.faults) > MAX_FAULTS:
            raise ValueError(f"scenario accepts at most {MAX_FAULTS} faults")
        reserved: set[int] = set()
        for fault in self.faults:
            if not isinstance(fault, Fault):
                raise ValueError("expected a typed fault")
            # Reordering requires an unaffected successor as its anchor.
            span = 2 if fault.kind == FaultKind.REORDER else fault.count
            sequences = set(range(fault.sequence, fault.sequence + span))
            if reserved & sequences:
                raise ValueError("scenario faults target overlapping source sequences")
            reserved.update(sequences)

    @classmethod
    def from_dict(cls, data: object) -> Scenario:
        if type(data) is not dict or data.keys() != {"name", "faults"} or type(data["faults"]) is not list:
            raise ValueError("scenario must contain a name and a fault list")
        if len(data["faults"]) > MAX_FAULTS:
            raise ValueError(f"scenario accepts at most {MAX_FAULTS} faults")
        return cls(data["name"], tuple(Fault.from_dict(fault) for fault in data["faults"]))

    def to_dict(self) -> dict:
        return {"name": self.name, "faults": [fault.to_dict() for fault in self.faults]}


DEFAULT_COMPARISON_SCENARIO = Scenario("feed-checks", (
    Fault(FaultKind.INTEGRITY, 1, label="quantity_mismatch"),
    Fault(FaultKind.DELAY, 2, ticks=5),
    Fault(FaultKind.DUPLICATE, 4),
    Fault(FaultKind.DROP, 6),
    Fault(FaultKind.REORDER, 8),
    Fault(FaultKind.STALE, 11, ticks=4),
    Fault(FaultKind.DEGRADATION, 13, ticks=7, count=3),
    Fault(FaultKind.INVALID, 17),
))


@runtime_checkable
class ScenarioAgent(Protocol):
    """Supply a bounded scenario schedule for one synthetic workload."""

    def schedule(self, seed: int, steps: int) -> Scenario: ...


@dataclass(frozen=True, slots=True)
class FixedScenarioAgent:
    scenario: Scenario

    def schedule(self, seed: int, steps: int) -> Scenario:
        return self.scenario


@dataclass(frozen=True, slots=True)
class FeedDelivery:
    sequence: int
    source_tick: int
    delivery_tick: int
    event: Event | None


@dataclass(frozen=True, slots=True)
class FaultObservation:
    sequence: int
    kind: FaultKind
    signal: SignalKind
    start_tick: int
    settled_tick: int
    label: str | None


@dataclass(frozen=True, slots=True)
class Alert:
    sequence: int
    signal: SignalKind
    tick: int
    reason: str


@dataclass(frozen=True, slots=True)
class Observation:
    forwarded: tuple[FeedDelivery, ...]
    alerts: tuple[Alert, ...]


class Defense(Protocol):
    """Monitor the delivered feed and return the events passed to consumers."""

    def inspect(self, deliveries: tuple[FeedDelivery, ...]) -> Observation: ...


def make_feed(
    events: tuple[Event, ...], scenario: Scenario
) -> tuple[tuple[FeedDelivery, ...], tuple[FaultObservation, ...]]:
    """Apply declared edits to a copy of the synthetic feed."""
    if not scenario.faults:
        return tuple(FeedDelivery(event.sequence, event.tick, event.tick, event) for event in events), ()
    fault_by_sequence: dict[int, Fault] = {}
    for fault in scenario.faults:
        last = fault.sequence if fault.kind == FaultKind.REORDER else fault.sequence + fault.count - 1
        if last > len(events) or (fault.kind == FaultKind.REORDER and last == len(events)):
            raise ValueError(f"{fault.kind.value} fault at sequence {fault.sequence} exceeds this transcript")
        for sequence in range(fault.sequence, fault.sequence + fault.count):
            fault_by_sequence[sequence] = fault

    rows: list[tuple[int, int, FeedDelivery]] = []
    truth: list[FaultObservation] = []
    for event in events:
        delivery = FeedDelivery(event.sequence, event.tick, event.tick, event)
        order_key = event.sequence * 2
        fault = fault_by_sequence.get(event.sequence)
        if fault is None:
            rows.append((delivery.delivery_tick, order_key, delivery))
            continue
        kind = fault.kind
        if kind in {FaultKind.DELAY, FaultKind.DEGRADATION}:
            delivery = replace(delivery, delivery_tick=event.tick + fault.ticks)
        elif kind == FaultKind.REORDER:
            delivery = replace(delivery, delivery_tick=events[event.sequence].tick)
            order_key += 3
        elif kind == FaultKind.STALE:
            delivery = replace(delivery, source_tick=event.tick - fault.ticks)
        elif kind == FaultKind.DUPLICATE:
            rows.append((delivery.delivery_tick, order_key + 1, delivery))
        elif kind == FaultKind.INVALID:
            delivery = replace(delivery, event=None)
        elif kind == FaultKind.INTEGRITY:
            if event.kind not in {EventKind.ACCEPTED, EventKind.CANCELED, EventKind.FILL}:
                raise ValueError(f"integrity fault at sequence {event.sequence} requires a quantity-bearing event")
            # This fixture changes only the public record, using an inconsistent remainder sentinel.
            delivery = replace(delivery, event=replace(event, remaining=-1))
        if kind != FaultKind.DROP:
            rows.append((delivery.delivery_tick, order_key, delivery))
        truth.append(FaultObservation(
            event.sequence, kind, _FAULT_SIGNAL.get(kind, SignalKind.TIMING), event.tick, delivery.delivery_tick, fault.label,
        ))
    rows.sort(key=lambda row: (row[0], row[1]))
    return tuple(row[2] for row in rows), tuple(truth)


class BaselineMonitor:
    """Flag missing payloads and pass through all structurally readable deliveries."""

    def inspect(self, deliveries: tuple[FeedDelivery, ...]) -> Observation:
        forwarded, alerts = [], []
        for delivery in deliveries:
            if delivery.event is None:
                alerts.append(Alert(delivery.sequence, SignalKind.INVALID, delivery.delivery_tick, "missing_payload"))
            else:
                forwarded.append(delivery)
        return Observation(tuple(forwarded), tuple(alerts))


class SequenceDefense:
    """Check feed sequence, freshness, and basic record consistency."""

    def inspect(self, deliveries: tuple[FeedDelivery, ...]) -> Observation:
        forwarded, alerts = [], []
        seen: set[int] = set()
        highest = 0
        for delivery in deliveries:
            sequence, tick = delivery.sequence, delivery.delivery_tick
            if sequence in seen:
                alerts.append(Alert(sequence, SignalKind.DUPLICATE, tick, "repeated_source_sequence"))
                continue
            seen.add(sequence)
            if sequence > highest:
                for missing in range(highest + 1, sequence):
                    alerts.append(Alert(missing, SignalKind.TIMING, tick, "sequence_gap"))
                highest = sequence
            if tick - delivery.source_tick > TIMELY_TICKS:
                alerts.append(Alert(sequence, SignalKind.TIMING, tick, "late_or_stale"))
            if delivery.event is None:
                alerts.append(Alert(sequence, SignalKind.INVALID, tick, "missing_payload"))
                continue
            if delivery.event.remaining is not None and delivery.event.remaining < 0:
                alerts.append(Alert(sequence, SignalKind.INTEGRITY, tick, "negative_remaining_quantity"))
                continue
            forwarded.append(delivery)
        return Observation(tuple(forwarded), tuple(alerts))
