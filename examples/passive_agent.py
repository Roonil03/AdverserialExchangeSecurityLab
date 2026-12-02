def decide(snapshot):
    """Join both sides of the book, using default ticks for an empty side."""
    bid = snapshot.get("best_bid")
    ask = snapshot.get("best_ask")
    orders = []
    if bid is None:
        bid = min(99, ask - 1) if ask is not None else 99
    if ask is None:
        ask = max(101, bid + 1)
    if bid >= 1:
        orders.append({"kind": "submit", "order_id": "bid", "side": "buy", "price": bid, "quantity": 1})
    if ask <= 1_000_000_000:
        orders.append({"kind": "submit", "order_id": "ask", "side": "sell", "price": ask, "quantity": 1})
    return orders
