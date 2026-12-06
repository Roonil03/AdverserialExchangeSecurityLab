"""Reconstruct observed market data and report source-appropriate evidence."""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from decimal import Decimal
from itertools import islice
from pathlib import Path
from zlib import crc32

from .book import Side
from .feed_sources import (
    BookFrame,
    FeedInput,
    KRAKEN_DEPTHS,
    MAX_LEVELS,
    kraken_frames,
    lobster_frames,
    tardis_frames,
)
from .market import _hash_record


FEED_REPORT_VERSION = 1
DEFAULT_FEED_LIMIT = 10_000
MAX_FEED_LIMIT = 250_000
_CLOCKS = {
    "kraken": "exchange_utc_ns",
    "lobster": "nanoseconds_since_market_local_midnight",
    "tardis": "collector_utc_ns",
}
_LOBSTER_EVENTS = (
    "submission", "partial_cancel", "deletion", "visible_execution", "hidden_execution", "cross_trade", "trading_halt",
)

PriceLevels = dict[Decimal, tuple[Decimal, Decimal]]


def _number_text(number: Decimal) -> str:
    exact = format(number, "f")
    return exact.rstrip("0").rstrip(".") if "." in exact else exact


def _checksum_digits(number: Decimal) -> str:
    return format(number, "f").replace(".", "").lstrip("0")


class _ObservedBook:
    def __init__(self) -> None:
        self.sides: dict[Side, PriceLevels] = {Side.BUY: {}, Side.SELL: {}}

    def apply(self, frame: BookFrame, depth: int | None) -> None:
        if frame.snapshot:
            for entries in self.sides.values():
                entries.clear()
        for side, price, quantity in frame.levels:
            entries = self.sides[side]
            if quantity == 0:
                entries.pop(price, None)
            else:
                # Keep the last wire representation of both numbers for Kraken CRC32.
                entries[price] = (price, quantity)
        if depth is not None:
            for side, entries in self.sides.items():
                if len(entries) > depth:
                    self.sides[side] = {price: (price, qty) for price, qty in self.ordered(side)[:depth]}
        if sum(map(len, self.sides.values())) > MAX_LEVELS:
            raise ValueError(f"reconstructed book exceeds {MAX_LEVELS} price levels")

    def ordered(self, side: Side) -> list[tuple[Decimal, Decimal]]:
        return sorted(self.sides[side].values(), reverse=side is Side.BUY)

    def kraken_checksum(self) -> int:
        digits = "".join(
            _checksum_digits(value)
            for side in (Side.SELL, Side.BUY)
            for level in self.ordered(side)[:10]
            for value in level
        )
        return crc32(digits.encode("ascii"))

    def crossed(self) -> bool:
        bids, asks = self.sides[Side.BUY], self.sides[Side.SELL]
        return bool(bids and asks and max(bids) >= min(asks))

    def visible_size(self, side: Side, price: Decimal, depth: int) -> Decimal | None:
        entries = self.sides[side]
        if price in entries:
            return entries[price][1]
        if len(entries) < depth or (price > min(entries) if side is Side.BUY else price < max(entries)):
            return Decimal(0)
        return None

    def evidence(self) -> dict:
        levels = {
            label: [[_number_text(price), _number_text(qty)] for price, qty in self.ordered(side)]
            for label, side in (("bids", Side.BUY), ("asks", Side.SELL))
        }
        return {
            "state_sha256": _hash_record(levels),
            "bid_levels": len(levels["bids"]),
            "ask_levels": len(levels["asks"]),
            "bids": levels["bids"][:10],
            "asks": levels["asks"][:10],
        }


class _FeedReplay:
    def __init__(self, source: str, depth: int) -> None:
        self.source = source
        self.depth = depth
        self.book = _ObservedBook()
        self.feed: tuple[str | None, str | None] | None = None
        self.synchronized = False
        self.counts: Counter[str] = Counter()
        self.event_types: Counter[str] = Counter()
        self.first_ns: int | None = None
        self.last_ns: int | None = None
        self.first_source_ns: int | None = None
        self.last_source_ns: int | None = None
        self.first_mismatch: int | None = None
        self.last_resynchronization: int | None = None

    def accept(self, frame: BookFrame) -> None:
        identity = (frame.venue, frame.symbol)
        if self.feed is None:
            self.feed = identity
        if self.feed != identity:
            raise ValueError("replay input must contain one exchange and symbol")
        self.counts["frames"] += 1
        self.counts["snapshots" if frame.snapshot else "updates"] += 1
        self.counts["level_rows"] += len(frame.levels) if frame.input_level_rows is None else frame.input_level_rows
        if frame.timestamp_ns is not None:
            self.first_ns = frame.timestamp_ns if self.first_ns is None else self.first_ns
            self.last_ns = frame.timestamp_ns
        if self.first_source_ns is None:
            self.first_source_ns = frame.first_source_timestamp_ns
        if frame.source_timestamp_ns is not None:
            self.last_source_ns = frame.source_timestamp_ns

        if not frame.snapshot and not self.synchronized:
            self.counts["updates_while_unsynchronized"] += 1
            return

        was_synchronized = self.synchronized
        event = frame.event
        previous = None
        if event is not None:
            self.event_types[_LOBSTER_EVENTS[event.kind - 1]] += 1
            if event.kind == 4:
                self.counts["visible_executed_shares"] += event.shares
            if event.kind <= 4 and was_synchronized:
                previous = self.book.visible_size(event.side, event.price, frame.depth)

        self.book.apply(frame, self.depth if self.source == "kraken" else None)
        if frame.checksum is not None:
            if self.book.kraken_checksum() != frame.checksum:
                self._mismatch()
                self.synchronized = False
                return
            self.counts["reference_matches"] += 1
            if not was_synchronized and self.first_mismatch is not None:
                self.counts["resynchronizations"] += 1
                self.last_resynchronization = self.counts["frames"]

        if event is not None and event.kind <= 4:
            current = self.book.visible_size(event.side, event.price, frame.depth)
            if previous is None or current is None:
                self.counts["unverifiable_transitions"] += 1
            elif int(current) == int(previous) + (event.shares if event.kind == 1 else -event.shares):
                self.counts["reference_matches"] += 1
            else:
                self._mismatch()

        self.synchronized = True
        self.counts["crossed_books"] += self.book.crossed()

    def _mismatch(self) -> None:
        self.counts["reference_mismatches"] += 1
        if self.first_mismatch is None:
            self.first_mismatch = self.counts["frames"]

    def results(self) -> dict:
        if not self.counts["snapshots"]:
            raise ValueError("input contains no book snapshot within the replay limit")
        reference = None
        if self.source in ("kraken", "lobster"):
            reference = {
                "type": "kraken_top_10_crc32" if self.source == "kraken" else "lobster_visible_level_size",
                "matches": self.counts["reference_matches"],
                "mismatches": self.counts["reference_mismatches"],
                "first_mismatch_frame": self.first_mismatch,
            }
        if self.source == "lobster":
            reference["unverifiable_transitions"] = self.counts["unverifiable_transitions"]
        if self.source == "kraken":
            reference["resynchronizations"] = self.counts["resynchronizations"]
            reference["last_resynchronization_frame"] = self.last_resynchronization
        report = {
            "venue": self.feed[0],
            "symbol": self.feed[1],
            "time": {
                "clock": _CLOCKS[self.source],
                "first_ns": self.first_ns,
                "last_ns": self.last_ns,
            },
            "frames": self.counts["frames"],
            "snapshots": self.counts["snapshots"],
            "updates": self.counts["updates"],
            "level_rows": self.counts["level_rows"],
            "crossed_books": self.counts["crossed_books"],
            "updates_while_unsynchronized": self.counts["updates_while_unsynchronized"],
            "reference": reference,
            "final_book": self.book.evidence() if self.synchronized else None,
        }
        if self.source == "tardis":
            report["time"]["first_exchange_timestamp_ns"] = self.first_source_ns
            report["time"]["last_exchange_timestamp_ns"] = self.last_source_ns
        if self.source == "lobster":
            report["message_counts"] = dict(self.event_types)
            report["visible_executed_shares"] = self.counts["visible_executed_shares"]
        return report


def replay_feed(
    source: str,
    path: Path,
    *,
    orderbook: Path | None = None,
    depth: int | None = None,
    limit: int = DEFAULT_FEED_LIMIT,
) -> dict:
    """Replay a bounded prefix of one captured or historical market-data stream."""
    if source not in _CLOCKS:
        raise ValueError("expected a kraken, lobster or tardis feed")
    if type(limit) is not int or not 1 <= limit <= MAX_FEED_LIMIT:
        raise ValueError(f"feed limit must be between 1 and {MAX_FEED_LIMIT} frames")
    if (source == "lobster") != (orderbook is not None):
        raise ValueError("--orderbook is required for LOBSTER and applies only to that source")
    if depth is not None and (source != "kraken" or depth not in KRAKEN_DEPTHS):
        raise ValueError("--depth applies only to Kraken and must be 10, 25, 100, 500 or 1000")
    capture_depth = depth if depth is not None else 10
    primary = FeedInput(Path(path))
    inputs = [primary]
    if source == "kraken":
        frames = kraken_frames(primary, capture_depth)
    elif source == "lobster":
        secondary = FeedInput(Path(orderbook))
        inputs.append(secondary)
        frames = lobster_frames(primary, secondary)
    else:
        frames = tardis_frames(primary)

    replay = _FeedReplay(source, capture_depth)
    with closing(frames):
        for frame in islice(frames, limit):
            replay.accept(frame)
    observed = replay.results()
    return {
        "format_version": FEED_REPORT_VERSION,
        "status": "mismatch" if replay.first_mismatch is not None else "ok",
        "source": source,
        "input": [item.manifest() for item in inputs],
        "frame_limit": limit,
        "limit_reached": observed["frames"] == limit,
        "kraken_depth": capture_depth if source == "kraken" else None,
        "observed": observed,
    }
