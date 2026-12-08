"""Offline continuity and recovery trials with fixture-owned reference evidence."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
import json
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter_ns

from .book import Side
from .feed_sources import BookFrame, Level, MAX_LEVELS, _decimal
from .market import _hash_record
from .market_data import _ObservedBook


FORMAT_VERSION = 1
FIXTURE_DEPTH = 12
FINAL_SEQUENCE = 20
DEFAULT_TRIALS = 100
MAX_TRIALS = 1_000


class RecoveryState(StrEnum):
    HEALTHY = "healthy"
    STALE = "stale"
    RECOVERING = "recovering"
    VERIFIED = "verified"


@dataclass(frozen=True, slots=True)
class SequencedFrame:
    """A fixture sequence and simulated receipt tick with a received payload."""

    sequence: int
    receipt_tick: int
    frame: BookFrame | None


class RecoveryGate:
    """Publish verified states using reference hashes held independently of deliveries."""

    def __init__(
        self, initial: SequencedFrame, *, expected_hashes: Mapping[int, str],
        checkpoint_sequences: Iterable[int], depth: int,
    ) -> None:
        if type(depth) is not int or not 1 <= depth <= MAX_LEVELS // 2:
            raise ValueError("invalid recovery depth")
        self._expected = dict(expected_hashes)
        self._checkpoints = frozenset(checkpoint_sequences)
        if not self._checkpoints <= self._expected.keys():
            raise ValueError("checkpoint sequences require independent evidence")
        self._depth = depth
        frame = initial.frame
        if (
            not isinstance(frame, BookFrame) or frame.snapshot is not True
            or type(initial.sequence) is not int or initial.sequence < 0
            or type(initial.receipt_tick) is not int or initial.receipt_tick < 0
        ):
            raise ValueError("expected a trusted initial snapshot")
        if type(frame.venue) is not str or not frame.venue or type(frame.symbol) is not str or not frame.symbol:
            raise ValueError("initial snapshot must identify the fixture venue and symbol")
        self._identity = (frame.venue, frame.symbol)
        self._validate(frame)
        book = _ObservedBook()
        book.apply(frame, depth)
        if book.crossed() or book.evidence()["state_sha256"] != self._expected.get(initial.sequence):
            raise ValueError("initial snapshot differs from independent evidence")
        self._book: _ObservedBook | None = book
        self._state = RecoveryState.HEALTHY
        self._sequence = initial.sequence
        self._highest_seen = initial.sequence
        self._receipt_tick = initial.receipt_tick

    @property
    def state(self) -> RecoveryState:
        return self._state

    @property
    def trusted_book(self) -> dict | None:
        """Return a fresh book report only while the publication gate is open."""
        if self._state in (RecoveryState.HEALTHY, RecoveryState.VERIFIED):
            assert self._book is not None
            return self._book.evidence()
        return None

    def _validate(self, frame: BookFrame) -> None:
        if (frame.venue, frame.symbol) != self._identity:
            raise ValueError("wrong_feed")
        if type(frame.snapshot) is not bool or type(frame.levels) is not tuple or len(frame.levels) > 2 * self._depth:
            raise ValueError("invalid_payload")
        if not frame.levels and not frame.snapshot:
            raise ValueError("empty_update")
        sides: dict[Side, set[Decimal]] = {Side.BUY: set(), Side.SELL: set()}
        for row in frame.levels:
            if type(row) is not tuple or len(row) != 3:
                raise ValueError("invalid_level")
            side, price, quantity = row
            if not isinstance(side, Side) or type(price) is not Decimal or type(quantity) is not Decimal:
                raise ValueError("invalid_level")
            _decimal(price, "price")
            _decimal(quantity, "quantity", allow_zero=not frame.snapshot)
            if price in sides[side]:
                raise ValueError("duplicate_price_level")
            sides[side].add(price)
        if frame.snapshot and any(len(prices) > self._depth for prices in sides.values()):
            raise ValueError("snapshot_exceeds_depth")

    def _decision(self, delivery: SequencedFrame, reason: str, digest: str | None = None) -> dict:
        can_publish = self._state in (RecoveryState.HEALTHY, RecoveryState.VERIFIED)
        return {
            "sequence": delivery.sequence if type(delivery.sequence) is int else None,
            "receipt_tick": delivery.receipt_tick if type(delivery.receipt_tick) is int else None,
            "state": self._state.value,
            "reason": reason,
            "candidate_sha256": digest,
            "trusted_sha256": digest if can_publish else None,
        }

    def _stale(self, delivery: SequencedFrame, reason: str, digest: str | None = None) -> dict:
        self._book = None
        self._state = RecoveryState.STALE
        return self._decision(delivery, reason, digest)

    def receive(self, delivery: SequencedFrame) -> dict:
        """Return the decision for a delivery, including a diagnostic when publication is blocked."""
        sequence, receipt_tick = delivery.sequence, delivery.receipt_tick
        if type(receipt_tick) is not int or receipt_tick < self._receipt_tick:
            return self._stale(delivery, "invalid_receipt_tick")
        self._receipt_tick = receipt_tick
        if type(sequence) is not int or sequence not in self._expected:
            return self._stale(delivery, "unknown_sequence")
        self._highest_seen = max(self._highest_seen, sequence)

        frame = delivery.frame
        if frame is None:
            return self._stale(delivery, "missing_payload")
        if not isinstance(frame, BookFrame):
            return self._stale(delivery, "invalid_payload")
        try:
            self._validate(frame)
        except ValueError as error:
            return self._stale(delivery, str(error))

        if frame.snapshot:
            return self._receive_snapshot(delivery, frame)
        if self._state is RecoveryState.STALE:
            return self._decision(delivery, "awaiting_snapshot")
        if sequence == self._sequence:
            return self._stale(delivery, "duplicate_sequence")
        if sequence < self._sequence:
            return self._stale(delivery, "old_sequence")
        if sequence != self._sequence + 1:
            return self._stale(delivery, "sequence_gap")

        assert self._book is not None
        self._book.apply(frame, self._depth)
        digest = self._book.evidence()["state_sha256"]
        if self._book.crossed() or digest != self._expected[sequence]:
            return self._stale(delivery, "update_mismatch", digest)
        self._sequence = sequence
        if self._state is RecoveryState.RECOVERING:
            self._state = RecoveryState.VERIFIED
            return self._decision(delivery, "recovery_verified", digest)
        return self._decision(delivery, "contiguous_update", digest)

    def _receive_snapshot(self, delivery: SequencedFrame, frame: BookFrame) -> dict:
        sequence = delivery.sequence
        if self._state is not RecoveryState.STALE:
            return self._stale(delivery, "unexpected_snapshot")
        if sequence < self._highest_seen or sequence <= self._sequence:
            return self._stale(delivery, "old_snapshot")
        if sequence not in self._checkpoints:
            return self._stale(delivery, "unapproved_snapshot")
        book = _ObservedBook()
        book.apply(frame, self._depth)
        digest = book.evidence()["state_sha256"]
        if book.crossed() or digest != self._expected[sequence]:
            return self._stale(delivery, "snapshot_mismatch", digest)
        self._book = book
        self._sequence = sequence
        self._state = RecoveryState.RECOVERING
        return self._decision(delivery, "snapshot_accepted", digest)


@dataclass(frozen=True, slots=True)
class _Fixture:
    initial: SequencedFrame
    deliveries: tuple[SequencedFrame, ...]
    expected: dict[int, str]
    gap: int
    continuity_fault: str
    checkpoint: int
    detection_tick: int
    snapshot_tick: int
    verification_tick: int


def _fixed_point(units: int, scale: int) -> str:
    whole, fraction = divmod(units, 10**scale)
    return f"{whole}.{fraction:0{scale}d}".rstrip("0").rstrip(".")


def _fixture(seed: int) -> _Fixture:
    clock = Random(f"recovery-clock:{seed}")
    gap = clock.randint(3, 8)
    continuity_fault = "omitted" if seed % 2 else "delayed"
    checkpoint = gap + 3
    snapshot_tick = gap + clock.randint(6, 9)
    verification_tick = snapshot_tick + clock.randint(1, 5)
    source = Random(seed)
    center = 1_000_000 + source.randrange(1_000)
    prices = {
        side: [center + offset * (1 if side is Side.SELL else -1) for offset in range(1, FIXTURE_DEPTH + 1)]
        for side in Side
    }
    levels = {side: {price: source.randint(1, 500) for price in prices[side]} for side in Side}
    changed = source.sample([(side, price) for side in Side for price in prices[side]], FINAL_SEQUENCE)

    def book_frame(snapshot: bool, rows: Iterable[Level]) -> BookFrame:
        return BookFrame(snapshot, tuple(rows), None, symbol="RECOVERY/TEST", venue="synthetic")

    def level(side: Side, price: int, quantity: int) -> Level:
        return side, Decimal(_fixed_point(price, 4)), Decimal(_fixed_point(quantity, 3))

    expected: dict[int, str] = {}
    snapshots: dict[int, BookFrame] = {}
    updates: dict[int, BookFrame] = {}
    for sequence in range(FINAL_SEQUENCE + 1):
        if sequence:
            side, price = changed[sequence - 1]
            previous = levels[side][price]
            quantity = source.randint(0, 500)
            if quantity == previous:
                quantity = previous + 1
            if quantity:
                levels[side][price] = quantity
            else:
                del levels[side][price]
            updates[sequence] = book_frame(False, [level(side, price, quantity)])

        # The fixture computes its full reference directly from the independent source-side maps.
        expected[sequence] = _hash_record({
            name: [[_fixed_point(price, 4), _fixed_point(levels[side][price], 3)]
                   for price in sorted(levels[side], reverse=side is Side.BUY)]
            for name, side in (("bids", Side.BUY), ("asks", Side.SELL))
        })
        if sequence in (0, gap - 1, checkpoint):
            snapshots[sequence] = book_frame(True, (
                level(side, price, quantity) for side in Side for price, quantity in levels[side].items()
            ))

    wrong_snapshot = book_frame(True, snapshots[checkpoint].levels[1:])
    deliveries = [SequencedFrame(sequence, sequence, updates[sequence]) for sequence in range(1, gap)]
    deliveries.append(SequencedFrame(gap + 1, gap + 1, updates[gap + 1]))
    if continuity_fault == "delayed":
        deliveries.append(SequencedFrame(gap, gap + 2, updates[gap]))
    deliveries.extend((
        SequencedFrame(gap + 2, gap + 3, updates[gap + 2]),
        SequencedFrame(gap - 1, gap + 4, snapshots[gap - 1]),
        SequencedFrame(checkpoint, gap + 5, wrong_snapshot),
        SequencedFrame(checkpoint, snapshot_tick, snapshots[checkpoint]),
    ))
    deliveries.extend(
        SequencedFrame(sequence, verification_tick + sequence - checkpoint - 1, updates[sequence])
        for sequence in range(checkpoint + 1, FINAL_SEQUENCE + 1)
    )
    return _Fixture(
        SequencedFrame(0, 0, snapshots[0]), tuple(deliveries), expected, gap, continuity_fault, checkpoint,
        gap + 1, snapshot_tick, verification_tick,
    )


def _delivery_record(delivery: SequencedFrame) -> dict:
    assert delivery.frame is not None
    return {
        "sequence": delivery.sequence,
        "receipt_tick": delivery.receipt_tick,
        "kind": "snapshot" if delivery.frame.snapshot else "update",
        "levels": [[side.value, format(price, "f"), format(quantity, "f")]
                   for side, price, quantity in delivery.frame.levels],
    }


def _trial(seed: int, *, wall_clock: bool) -> tuple[dict, int | None]:
    fixture = _fixture(seed)
    checkpoints = (fixture.gap - 1, fixture.checkpoint)
    gate = RecoveryGate(
        fixture.initial, expected_hashes=fixture.expected, checkpoint_sequences=checkpoints, depth=FIXTURE_DEPTH,
    )
    ungated = _ObservedBook()
    ungated.apply(fixture.initial.frame, FIXTURE_DEPTH)
    initial_hash = gate.trusted_book["state_sha256"]
    ungated_hash = ungated.evidence()["state_sha256"]
    trace = [{
        **_delivery_record(fixture.initial), "state": gate.state.value, "reason": "trusted_initial_snapshot",
        "expected_sha256": fixture.expected[0], "candidate_sha256": initial_hash,
        "trusted_sha256": initial_hash, "ungated_sha256": ungated_hash,
    }]
    guarded_unverified = ungated_unverified = 0
    guarded_mismatches = ungated_mismatches = 0
    snapshot_received = verified = None
    snapshot_start_ns = elapsed_ns = None
    verified_hash = None
    for delivery in fixture.deliveries:
        started_ns = perf_counter_ns() if wall_clock else None
        decision = gate.receive(delivery)
        if decision["reason"] == "snapshot_accepted":
            snapshot_received = delivery.receipt_tick
            snapshot_start_ns = started_ns
        if decision["reason"] == "recovery_verified":
            verified = delivery.receipt_tick
            verified_hash = decision["trusted_sha256"]
            if snapshot_start_ns is not None:
                elapsed_ns = perf_counter_ns() - snapshot_start_ns

        ungated.apply(delivery.frame, FIXTURE_DEPTH)
        ungated_hash = ungated.evidence()["state_sha256"]
        expected_hash = fixture.expected[delivery.sequence]
        trusted_hash = decision["trusted_sha256"]
        blocked = fixture.detection_tick <= delivery.receipt_tick < fixture.verification_tick
        guarded_mismatch = trusted_hash is not None and trusted_hash != expected_hash
        ungated_mismatch = ungated_hash != expected_hash
        guarded_unverified += guarded_mismatch or (trusted_hash is not None and blocked)
        ungated_unverified += ungated_mismatch or blocked
        guarded_mismatches += guarded_mismatch
        ungated_mismatches += ungated_mismatch
        trace.append({
            **_delivery_record(delivery), **decision, "expected_sha256": expected_hash, "ungated_sha256": ungated_hash,
        })

    expected_final = fixture.expected[FINAL_SEQUENCE]
    guarded_final = gate.trusted_book
    reference = [{"sequence": sequence, "state_sha256": digest} for sequence, digest in fixture.expected.items()]
    simulated_ticks = verified - snapshot_received if verified is not None and snapshot_received is not None else None
    return {
        "seed": seed,
        "manifest": {
            "missing_at_sequence": fixture.gap, "continuity_fault": fixture.continuity_fault,
            "approved_checkpoint_sequences": list(checkpoints),
            "expected_gap_detection_tick": fixture.detection_tick, "expected_verification_tick": fixture.verification_tick,
            "delivery_sha256": _hash_record([_delivery_record(fixture.initial), *map(_delivery_record, fixture.deliveries)]),
            "reference_sha256": _hash_record(reference), "expected_states": reference,
        },
        "comparison": {
            "guarded_unverified_outputs": guarded_unverified,
            "ungated_unverified_outputs": ungated_unverified,
            "guarded_state_mismatches": guarded_mismatches,
            "ungated_state_mismatches": ungated_mismatches,
            "guarded_exact_at_verification": verified_hash == fixture.expected[fixture.checkpoint + 1],
            "guarded_exact_final_book": guarded_final is not None and guarded_final["state_sha256"] == expected_final,
            "ungated_exact_final_book": ungated_hash == expected_final,
        },
        "received_snapshot_tick": snapshot_received,
        "verified_tick": verified,
        "snapshot_to_verified_ticks": simulated_ticks,
        "trace": trace,
    }, elapsed_ns


def _distribution(values: list[int]) -> dict | None:
    if not values:
        return None
    ordered = sorted(values)
    return {
        "min": ordered[0], "median": median(ordered),
        "p95": ordered[(95 * len(ordered) + 99) // 100 - 1], "max": ordered[-1],
    }


def compare_recovery(seed: int = 1, trials: int = DEFAULT_TRIALS, *, wall_clock: bool = False) -> dict:
    """Compare gated and ungated processing of matched seeded delivery schedules."""
    if type(seed) is not int or type(trials) is not int or not 1 <= trials <= MAX_TRIALS:
        raise ValueError(f"provide an integer seed and 1 to {MAX_TRIALS} trials")
    runs, elapsed = [], []
    for trial_seed in range(seed, seed + trials):
        run, duration = _trial(trial_seed, wall_clock=wall_clock)
        runs.append(run)
        if duration is not None:
            elapsed.append({"seed": trial_seed, "snapshot_to_verified_ns": duration})

    comparative = {
        key: sum(run["comparison"][key] for run in runs)
        for key in runs[0]["comparison"]
    }
    ticks = [run["snapshot_to_verified_ticks"] for run in runs if run["snapshot_to_verified_ticks"] is not None]
    passed = (
        comparative["guarded_unverified_outputs"] == 0
        and comparative["guarded_exact_at_verification"] == trials
        and comparative["guarded_exact_final_book"] == trials
        and len(ticks) == trials
    )
    report = {
        "status": "ok" if passed else "failed",
        "manifest": {
            "format_version": FORMAT_VERSION, "first_seed": seed, "trials": trials,
            "depth_per_side": FIXTURE_DEPTH, "source_frames_per_trial": FINAL_SEQUENCE + 1,
            "source": "synthetic_sequenced_level2", "reference": "independent_unperturbed_full_book_sha256",
        },
        "summary": {
            **comparative, "verified_trials": len(ticks),
            "trials_by_continuity_fault": dict(Counter(run["manifest"]["continuity_fault"] for run in runs)),
            "snapshot_to_verified_simulated_ticks": _distribution(ticks),
        },
        "trials": runs,
    }
    if wall_clock:
        report["wall_clock"] = {
            "snapshot_to_verified_nanoseconds": _distribution([row["snapshot_to_verified_ns"] for row in elapsed]),
            "trials": elapsed,
        }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare offline feed recovery across seeded trials.")
    parser.add_argument("--seed", type=int, default=1, help="first trial seed")
    parser.add_argument("--trials", type=int, default=DEFAULT_TRIALS, help="number of seeded trials")
    parser.add_argument("--output", type=Path, help="save the full report and traces as JSON")
    parser.add_argument("--wall-clock", action="store_true", help="include separately measured wall-clock timings")
    args = parser.parse_args()
    try:
        report = compare_recovery(args.seed, args.trials, wall_clock=args.wall_clock)
        if args.output is not None:
            from .__main__ import _write_evidence

            _write_evidence(args.output, report)
    except (ValueError, OSError) as error:
        parser.error(str(error))

    overview = {key: report[key] for key in ("status", "manifest", "summary")}
    if args.wall_clock:
        overview["wall_clock"] = {"snapshot_to_verified_nanoseconds": report["wall_clock"]["snapshot_to_verified_nanoseconds"]}
    print(json.dumps(overview, indent=2, sort_keys=True))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
