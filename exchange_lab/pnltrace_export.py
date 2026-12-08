"""Export one synthetic passive order to the existing PnLTrace adapter."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .__main__ import _write_evidence
from .book import CancelIntent, EventKind, OrderBook, OrderIntent, Side


_EPOCH_MS = 1_700_000_000_000
_TICK_MS = 100


def _time(tick: int) -> int:
    return _EPOCH_MS + tick * _TICK_MS


def _usd(cents: int) -> str:
    whole, remainder = divmod(abs(cents), 100)
    return f"{'-' if cents < 0 else ''}{whole}.{remainder:02d}"


def export_example() -> dict:
    """Run a public synthetic example and return the adapter's native JSON shape."""
    key = {"instrument": "LAB", "strategy": "passive-demo", "signal": "resting-buy"}
    order = OrderIntent(1, "example-buyer", key["signal"], Side.BUY, 99, 5)
    book = OrderBook()
    quotes = []

    def observe(tick: int) -> None:
        ask = book.snapshot().asks[0]
        quotes.append({
            "instrument": key["instrument"],
            "quoteId": f"ask-{tick:03d}",
            "timeMs": _time(tick),
            "priceTicks": ask.price,
            "source": "exchange-lab:synthetic-best-ask",
        })

    book.apply(OrderIntent(0, "liquidity", "opening-ask", Side.SELL, 100, 8))
    observe(0)
    book.apply(order)
    observe(1)
    book.apply(OrderIntent(2, "flow", "sell-two", Side.SELL, 99, 2))
    book.apply(OrderIntent(3, "flow", "sell-three", Side.SELL, 99, 3))
    book.apply(CancelIntent(4, "liquidity", "opening-ask"))
    book.apply(OrderIntent(4, "liquidity", "closing-ask", Side.SELL, 101, 8))
    for tick in (4, 13, 53):
        observe(tick)
    book.check_invariants()

    decision_ticks, closing_ticks = quotes[0]["priceTicks"], quotes[-1]["priceTicks"]
    fills = [
        {
            **key, "fillId": f"{order.order_id}:{event.sequence:08d}",
            "side": order.side.value, "shares": event.quantity, "fillTicks": event.price,
            "decisionTicks": decision_ticks, "fee": _usd(event.quantity), "decisionMs": _time(0),
            "arrivalMs": _time(order.tick), "fillMs": _time(event.tick),
        }
        for event in book.events
        if event.kind is EventKind.FILL and event.counterparty_order_id == order.order_id
    ]
    account = next(account for account in book.snapshot().accounts if account.owner == order.owner)
    fees = sum(fill["shares"] for fill in fills)
    pnl_cents = account.cash + closing_ticks * account.position - fees
    return {
        "currency": "USD", "tickSize": {"LAB": "0.01"}, "recordedPnl": _usd(pnl_cents),
        "startMs": _time(0), "endMs": _time(54),
        "positions": [{**key, "openingQuantity": 0, "openingTicks": decision_ticks, "closingTicks": closing_ticks}],
        # The existing adapter consumes fills, quotes and positions. This additive metadata preserves the intent.
        "orderIntents": [{
            **key, "orderId": order.order_id, "side": order.side.value,
            "shares": order.quantity, "limitTicks": order.price, "decisionMs": _time(0), "arrivalMs": _time(order.tick),
        }],
        "fills": fills, "quotes": quotes,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="save the synthetic adapter JSON")
    args = parser.parse_args()
    payload = export_example()
    try:
        if args.output:
            _write_evidence(args.output, payload)
        else:
            print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    except OSError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
