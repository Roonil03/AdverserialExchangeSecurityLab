"""Read provider data in file order and normalize prices and quantities exactly."""

from __future__ import annotations

from collections.abc import Iterator
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import gzip
import hashlib
from itertools import groupby, zip_longest
import json
import os
from pathlib import Path
import re
import stat
import zlib

from .book import Side


MAX_LINE_BYTES = 1024 * 1024
MAX_INPUT_BYTES = 256 * 1024 * 1024
MAX_LEVELS = 100_000
KRAKEN_DEPTHS = (10, 25, 100, 500, 1000)
TARDIS_COLUMNS = {"exchange", "symbol", "timestamp", "local_timestamp", "is_snapshot", "side", "price", "amount"}
Level = tuple[Side, Decimal, Decimal]
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_DECIMAL_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_RFC3339 = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})", re.ASCII)


@dataclass(frozen=True, slots=True)
class LobsterEvent:
    kind: int
    side: Side
    price: Decimal
    shares: int


@dataclass(frozen=True, slots=True)
class BookFrame:
    snapshot: bool
    levels: tuple[Level, ...]
    timestamp_ns: int | None
    symbol: str | None = None
    venue: str | None = None
    checksum: int | None = None
    event: LobsterEvent | None = None
    source_timestamp_ns: int | None = None
    first_source_timestamp_ns: int | None = None
    depth: int | None = None
    input_level_rows: int | None = None


class FeedInput:
    """Fingerprint the decompressed bytes actually read, including lookahead."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lines = 0
        self.bytes_read = 0
        self._hash = hashlib.sha256()

    def __iter__(self) -> Iterator[str]:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            if not self.path.is_file():
                raise ValueError(f"{self.path} must be a regular file")
            with os.fdopen(os.open(self.path, flags), "rb") as raw:
                if not stat.S_ISREG(os.fstat(raw.fileno()).st_mode):
                    raise ValueError(f"{self.path} must be a regular file")
                if self.path.suffix.lower() == ".gz":
                    with gzip.GzipFile(fileobj=raw) as decoded:
                        yield from self._lines(decoded)
                else:
                    yield from self._lines(raw)
        except (OSError, EOFError, zlib.error) as error:
            raise ValueError(f"could not read {self.path} ({error})") from None

    def _lines(self, source) -> Iterator[str]:
        while raw := source.readline(MAX_LINE_BYTES + 1):
            self.lines += 1
            self.bytes_read += len(raw)
            if len(raw) > MAX_LINE_BYTES or self.bytes_read > MAX_INPUT_BYTES:
                raise ValueError(f"{self.path}:{self.lines} exceeds the feed input limit")
            self._hash.update(raw)
            try:
                yield raw.decode("utf-8-sig" if self.lines == 1 else "utf-8")
            except UnicodeDecodeError:
                raise ValueError(f"{self.path}:{self.lines} is not UTF-8") from None

    def manifest(self) -> dict:
        return {
            "file": self.path.name,
            "lines_read": self.lines,
            "decompressed_bytes_read": self.bytes_read,
            "decompressed_prefix_sha256": self._hash.hexdigest(),
        }


def _decimal(raw: object, field: str, *, allow_zero: bool = False) -> Decimal:
    try:
        if type(raw) not in (str, int, Decimal):
            raise ValueError
        if isinstance(raw, str) and (len(raw) > 256 or not _DECIMAL_TEXT.fullmatch(raw)):
            raise ValueError
        value = Decimal(raw)
        if not value.is_finite():
            raise ValueError
        representation = value.as_tuple()
        if len(representation.digits) > 128 or not -256 <= representation.exponent <= 256:
            raise ValueError
        if value < 0 or (not allow_zero and value == 0):
            raise ValueError
        return value
    except (InvalidOperation, ValueError):
        raise ValueError(f"invalid {field}") from None


def _uint(raw: str, field: str) -> int:
    if len(raw) > 20 or not raw.isascii() or not raw.isdecimal():
        raise ValueError(f"invalid {field}")
    return int(raw)


def _rfc3339_ns(raw: object) -> int | None:
    if raw is None:
        return None
    match = _RFC3339.fullmatch(raw) if isinstance(raw, str) else None
    if match is None:
        raise ValueError("invalid Kraken timestamp")
    whole, fraction, offset = match.groups()
    if offset != "Z" and (int(offset[1:3]) > 23 or int(offset[4:]) > 59):
        raise ValueError("invalid Kraken timestamp")
    try:
        stamp = datetime.fromisoformat(whole + ("+00:00" if offset == "Z" else offset)) - _EPOCH
    except ValueError:
        raise ValueError("invalid Kraken timestamp") from None
    return (stamp.days * 86_400 + stamp.seconds) * 1_000_000_000 + int((fraction or "").ljust(9, "0"))


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError(f"invalid JSON number {value}")


def valid_kraken_symbol(value: object) -> bool:
    if not isinstance(value, str) or len(value) > 64:
        return False
    base, separator, quote = value.partition("/")
    return bool(base and separator and quote and "/" not in quote and all(
        character.isprintable() and not character.isspace() for character in value
    ))


def _kraken_pong_envelope(message: dict) -> bool:
    if not {"time_in", "time_out"} <= message.keys() <= {"time_in", "time_out", "req_id", "success", "error"}:
        return False
    if any(field in message and type(message[field]) is not field_type for field, field_type in (
        ("req_id", int), ("success", bool), ("error", str),
    )):
        return False
    return _rfc3339_ns(message["time_in"]) is not None and _rfc3339_ns(message["time_out"]) is not None


def kraken_message(raw: str) -> dict:
    try:
        message = json.loads(raw, parse_float=Decimal, parse_constant=_invalid_constant, object_pairs_hook=_unique_fields)
    except RecursionError:
        raise ValueError("Kraken JSON is nested too deeply") from None
    except InvalidOperation:
        raise ValueError("invalid Kraken JSON number") from None
    if not isinstance(message, dict):
        raise ValueError("expected a Kraken JSON object")
    for field in ("method", "channel"):
        if field in message and (not isinstance(message[field], str) or not message[field].strip()):
            raise ValueError(f"invalid Kraken {field}")
    if "method" not in message and "channel" not in message and not _kraken_pong_envelope(message):
        raise ValueError("unidentifiable Kraken message")
    if message.get("method") == "subscribe" and message.get("success") is False:
        raise ValueError(f"Kraken rejected the subscription ({str(message.get('error', 'unknown error'))[:200]})")
    return message


def kraken_subscription(
    message: dict, *, depth: int, symbol: str | None = None, require_snapshot: bool = False,
) -> str | None:
    """Validate a book acknowledgement when one is present."""
    if message.get("method") != "subscribe":
        return None
    result = message.get("result")
    if message.get("success") is not True or not isinstance(result, dict) or not isinstance(result.get("channel"), str):
        raise ValueError("invalid Kraken subscription acknowledgement")
    if result["channel"] != "book":
        return None
    pair, acknowledged_depth = result.get("symbol"), result.get("depth")
    if not valid_kraken_symbol(pair):
        raise ValueError("invalid Kraken subscription symbol")
    if type(acknowledged_depth) is not int or acknowledged_depth != depth:
        if require_snapshot:
            raise ValueError(f"Kraken did not acknowledge the requested book depth {depth}")
        raise ValueError("replay depth differs from the Kraken subscription; set --depth to the capture depth")
    if symbol is not None and symbol != pair:
        raise ValueError(f"Kraken acknowledged {pair} instead of {symbol}")
    if "snapshot" in result and type(result["snapshot"]) is not bool:
        raise ValueError("invalid Kraken subscription snapshot flag")
    if require_snapshot and result.get("snapshot") is False:
        raise ValueError("Kraken did not acknowledge the requested snapshot")
    return pair


def kraken_book_frames(message: dict, depth: int) -> tuple[BookFrame, ...]:
    if "method" in message or message.get("channel") != "book":
        return ()
    kind, data = message.get("type"), message.get("data")
    if kind not in ("snapshot", "update") or not isinstance(data, list) or not data:
        raise ValueError("invalid Kraken book message")
    return tuple(_kraken_frame(item, snapshot=kind == "snapshot", depth=depth) for item in data)


def kraken_frames(source: FeedInput, depth: int) -> Iterator[BookFrame]:
    symbol = None
    for raw in source:
        if not raw.strip():
            continue
        try:
            message = kraken_message(raw)
            acknowledged = kraken_subscription(message, depth=depth, symbol=symbol)
            frames = kraken_book_frames(message, depth)
            symbol = symbol or acknowledged or (frames[0].symbol if frames else None)
            if any(frame.symbol != symbol for frame in frames):
                raise ValueError("replay input must contain one exchange and symbol")
            yield from frames
        except ValueError as error:
            raise ValueError(f"{source.path}:{source.lines}: {error}") from None


def _kraken_frame(item: object, *, snapshot: bool, depth: int) -> BookFrame:
    if not isinstance(item, dict):
        raise ValueError("invalid Kraken book payload")
    symbol, checksum = item.get("symbol"), item.get("checksum")
    if not valid_kraken_symbol(symbol):
        raise ValueError("invalid Kraken symbol")
    if type(checksum) is not int or not 0 <= checksum <= 0xFFFFFFFF:
        raise ValueError("invalid Kraken checksum")
    if "bids" not in item and "asks" not in item:
        raise ValueError("Kraken payload has no book sides")
    levels = []
    for name, side in (("bids", Side.BUY), ("asks", Side.SELL)):
        values = item.get(name, None if snapshot else [])
        if not isinstance(values, list):
            raise ValueError(f"invalid Kraken {name}")
        if snapshot and len(values) > depth:
            raise ValueError("Kraken snapshot exceeds the replay depth; set --depth to the capture depth")
        prices: set[Decimal] = set()
        for row in values:
            if not isinstance(row, dict):
                raise ValueError(f"invalid Kraken {name} level")
            raw_price, raw_quantity = row.get("price"), row.get("qty")
            if type(raw_price) not in (int, Decimal) or type(raw_quantity) not in (int, Decimal):
                raise ValueError(f"Kraken {name} prices and quantities must be JSON numbers")
            price = _decimal(raw_price, "price")
            quantity = _decimal(raw_quantity, "quantity", allow_zero=not snapshot)
            if snapshot:
                if price in prices:
                    raise ValueError(f"duplicate Kraken {name} price in snapshot")
                prices.add(price)
            levels.append((side, price, quantity))
    if "timestamp" in item and item["timestamp"] is None:
        raise ValueError("invalid Kraken timestamp")
    return BookFrame(snapshot, tuple(levels), _rfc3339_ns(item.get("timestamp")), symbol, "kraken", checksum)


def _csv_rows(source: FeedInput) -> Iterator[tuple[int, list[str]]]:
    for raw in source:
        if not raw.strip():
            raise ValueError(f"{source.path}:{source.lines}: empty CSV row")
        try:
            yield source.lines, next(csv.reader((raw,), strict=True))
        except csv.Error as error:
            raise ValueError(f"{source.path}:{source.lines}: {error}") from None


def tardis_frames(source: FeedInput) -> Iterator[BookFrame]:
    rows = _tardis_rows(source)
    try:
        for arrival_ns, group in groupby(rows, key=lambda row: row[0]):
            levels: list[Level] = []
            # A snapshot in a new arrival group replaces the previous book, including on snapshot-only venues.
            previous_was_snapshot = False
            snapshot = False
            first_source_ns = None
            for count, (_, snapshot_row, source_ns, venue, symbol, level) in enumerate(group, 1):
                if count > MAX_LEVELS:
                    raise ValueError(f"{source.path}: too many price levels in one Tardis group")
                if first_source_ns is None:
                    first_source_ns = source_ns
                if snapshot_row and not previous_was_snapshot:
                    levels.clear()
                    snapshot = True
                previous_was_snapshot = snapshot_row
                levels.append(level)
            yield BookFrame(
                snapshot, tuple(levels), arrival_ns, symbol, venue,
                source_timestamp_ns=source_ns, first_source_timestamp_ns=first_source_ns, input_level_rows=count,
            )
    finally:
        rows.close()


def _tardis_rows(source: FeedInput) -> Iterator[tuple[int, bool, int, str, str, Level]]:
    with_rows = _csv_rows(source)
    _, header = next(with_rows, (0, []))
    if len(set(header)) != len(header) or not TARDIS_COLUMNS.issubset(header):
        raise ValueError(f"{source.path}: expected a Tardis incremental_book_L2 header")
    feed = None
    previous_arrival = -1
    for number, fields in with_rows:
        try:
            if len(fields) != len(header):
                raise ValueError("incorrect Tardis field count")
            row = dict(zip(header, fields))
            venue, symbol = row["exchange"], row["symbol"]
            if not venue.strip() or not symbol.strip() or max(len(venue), len(symbol)) > 64:
                raise ValueError("invalid Tardis exchange or symbol")
            if feed is None:
                feed = (venue, symbol)
            if (venue, symbol) != feed:
                raise ValueError("use a Tardis file for one exchange and symbol")
            arrival_ns = 1000 * _uint(row["local_timestamp"], "local_timestamp")
            source_ns = 1000 * _uint(row["timestamp"], "timestamp")
            if arrival_ns < previous_arrival:
                raise ValueError("Tardis local_timestamp moved backwards")
            previous_arrival = arrival_ns
            if row["is_snapshot"] not in ("true", "false") or row["side"] not in ("bid", "ask"):
                raise ValueError("invalid Tardis snapshot flag or side")
            side = Side.BUY if row["side"] == "bid" else Side.SELL
            level = (side, _decimal(row["price"], "price"), _decimal(row["amount"], "amount", allow_zero=True))
            yield arrival_ns, row["is_snapshot"] == "true", source_ns, venue, symbol, level
        except ValueError as error:
            raise ValueError(f"{source.path}:{number}: {error}") from None


def lobster_frames(messages: FeedInput, books: FeedInput) -> Iterator[BookFrame]:
    depth = None
    previous_time = -1
    for message, book in zip_longest(_csv_rows(messages), _csv_rows(books)):
        if message is None or book is None:
            raise ValueError("LOBSTER message and orderbook files have different row counts")
        number, fields = message
        try:
            stamp, event = _lobster_event(fields)
            if stamp < previous_time:
                raise ValueError("LOBSTER timestamp moved backwards")
            previous_time = stamp
        except ValueError as error:
            raise ValueError(f"{messages.path}:{number}: {error}") from None
        number, fields = book
        try:
            depth = len(fields) // 4 if depth is None else depth
            levels = _lobster_levels(fields, depth)
        except ValueError as error:
            raise ValueError(f"{books.path}:{number}: {error}") from None
        yield BookFrame(True, levels, stamp, venue="nasdaq", event=event, depth=depth)


def _lobster_event(fields: list[str]) -> tuple[int, LobsterEvent]:
    if len(fields) != 6:
        raise ValueError("expected six LOBSTER message columns")
    whole, separator, fraction = fields[0].partition(".")
    seconds = _uint(whole, "LOBSTER seconds since midnight")
    if seconds >= 86_400 or (separator and not 1 <= len(fraction) <= 9):
        raise ValueError("invalid LOBSTER timestamp")
    nanoseconds = seconds * 1_000_000_000 + _uint(fraction.ljust(9, "0"), "LOBSTER fractional seconds")
    kind = _uint(fields[1], "event type")
    if not 1 <= kind <= 7 or fields[5] not in ("-1", "1"):
        raise ValueError("invalid LOBSTER event type or direction")
    order_id = _uint(fields[2], "order ID")
    shares = _uint(fields[3], "share quantity")
    if kind == 7:
        if order_id or shares or fields[4] not in ("-1", "0", "1") or fields[5] != "-1":
            raise ValueError("invalid LOBSTER halt indicator")
        return nanoseconds, LobsterEvent(kind, Side.SELL, Decimal(fields[4]), shares)
    if kind <= 5 and not shares:
        raise ValueError("LOBSTER order event must have a positive share quantity")
    side = Side.BUY if fields[5] == "1" else Side.SELL
    return nanoseconds, LobsterEvent(kind, side, _lobster_price(fields[4]), shares)


def _lobster_price(raw: str) -> Decimal:
    price = _uint(raw, "LOBSTER price")
    if price == 0:
        raise ValueError("LOBSTER price must be positive")
    return Decimal(f"{price}e-4")


def _lobster_levels(fields: list[str], depth: int) -> tuple[Level, ...]:
    if not 1 <= depth <= 200 or len(fields) != 4 * depth:
        raise ValueError("LOBSTER orderbook rows must have a fixed depth of 1–200 price levels per side")
    levels = []
    for offset, side, placeholder in ((2, Side.BUY, "-9999999999"), (0, Side.SELL, "9999999999")):
        last_price = None
        at_placeholder = False
        for index in range(offset, len(fields), 4):
            price_raw, size_raw = fields[index:index + 2]
            size = _uint(size_raw, "displayed share quantity")
            if price_raw in ("-9999999999", "9999999999"):
                if price_raw != placeholder or size:
                    raise ValueError("invalid LOBSTER empty-level placeholder")
                at_placeholder = True
                continue
            price = _lobster_price(price_raw)
            if at_placeholder or not size or (
                last_price is not None and (price >= last_price if side is Side.BUY else price <= last_price)
            ):
                raise ValueError("LOBSTER prices must be strictly ordered with positive sizes ahead of placeholders")
            levels.append((side, price, Decimal(size)))
            last_price = price
    return tuple(levels)
