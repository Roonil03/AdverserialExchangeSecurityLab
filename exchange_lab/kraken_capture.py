"""Opt-in, bounded recording of a single public Kraken order-book stream."""

from __future__ import annotations

import json
from time import monotonic
from typing import TextIO

from .feed_sources import (
    KRAKEN_DEPTHS,
    MAX_LINE_BYTES,
    kraken_book_frames,
    kraken_message,
    kraken_subscription,
    valid_kraken_symbol,
)
from .market_data import _ObservedBook


KRAKEN_PUBLIC_WS = "wss://ws.kraken.com/v2"
MAX_CAPTURE_BYTES = 64 * 1024 * 1024


def capture_kraken(output: TextIO, *, symbol: str, depth: int, seconds: int) -> int:
    """Record native JSON without rewriting the decimal representation used by CRC32."""
    if not valid_kraken_symbol(symbol):
        raise ValueError("use a Kraken pair in BASE/QUOTE form, such as BTC/USD")
    if type(depth) is not int or depth not in KRAKEN_DEPTHS:
        raise ValueError("unsupported Kraken depth")
    if type(seconds) is not int or not 1 <= seconds <= 300:
        raise ValueError("capture seconds must be between 1 and 300")
    try:
        from websockets.exceptions import WebSocketException
        from websockets.sync.client import connect
    except ImportError:
        raise ValueError('live capture requires the optional package: python -m pip install "websockets>=14.2"') from None

    try:
        with connect(
            KRAKEN_PUBLIC_WS, open_timeout=10, close_timeout=2, max_size=MAX_LINE_BYTES - 1, max_queue=16,
        ) as connection:
            return _record(connection, output, symbol, depth, seconds)
    except (OSError, WebSocketException) as error:
        raise ValueError(f"Kraken capture failed ({error})") from None


def _record(connection, output: TextIO, symbol: str, depth: int, seconds: int) -> int:
    connection.send(json.dumps({
        "method": "subscribe",
        "params": {"channel": "book", "symbol": [symbol], "depth": depth, "snapshot": True},
    }))
    deadline = monotonic() + seconds
    count = 0
    bytes_written = 0
    received_snapshot = False
    book = _ObservedBook()
    while (remaining := deadline - monotonic()) > 0:
        try:
            raw = connection.recv(timeout=remaining)
        except TimeoutError:
            break
        if not isinstance(raw, str):
            raise ValueError("Kraken sent a non-text message")
        line = raw.replace("\r", " ").replace("\n", " ") + "\n"
        line_bytes = len(line.encode("utf-8"))
        if line_bytes > MAX_LINE_BYTES:
            raise ValueError("Kraken message exceeds the replay line limit")
        bytes_written += line_bytes
        if bytes_written > MAX_CAPTURE_BYTES:
            raise ValueError("Kraken capture exceeds 64 MiB; use a shorter duration or smaller depth")
        message = kraken_message(raw)
        kraken_subscription(message, depth=depth, symbol=symbol, require_snapshot=True)
        for frame in kraken_book_frames(message, depth):
            if frame.symbol != symbol:
                raise ValueError(f"Kraken sent a book for {frame.symbol} instead of {symbol}")
            if not received_snapshot and not frame.snapshot:
                raise ValueError(f"Kraken sent a book update before its snapshot for {symbol}")
            book.apply(frame, depth)
            if book.kraken_checksum() != frame.checksum:
                raise ValueError(f"Kraken checksum mismatch at captured message {count + 1}")
            received_snapshot |= frame.snapshot
        output.write(line)
        count += 1
    if not received_snapshot:
        raise ValueError(f"no Kraken snapshot for {symbol} arrived; check the pair or increase the capture duration")
    return count
