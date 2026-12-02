"""Price-time matching and immutable exchange records."""

from __future__ import annotations

from bisect import insort
from dataclasses import dataclass, replace
from enum import Enum
import re


MAX_TICK = 1_000_000
MAX_PRICE = 1_000_000_000
MAX_QUANTITY = 1_000_000_000
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"

    @property
    def opposite(self) -> Side:
        return Side.SELL if self == Side.BUY else Side.BUY


class EventKind(str, Enum):
    ACCEPTED = "accepted"
    FILL = "fill"
    CANCELED = "canceled"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class OrderIntent:
    tick: int
    owner: str
    order_id: str
    side: Side
    price: int
    quantity: int


@dataclass(frozen=True, slots=True)
class CancelIntent:
    tick: int
    owner: str
    order_id: str


Intent = OrderIntent | CancelIntent


@dataclass(frozen=True, slots=True)
class Event:
    sequence: int
    tick: int
    kind: EventKind
    owner: str
    order_id: str
    side: Side | None = None
    price: int | None = None
    quantity: int | None = None
    counterparty: str | None = None
    counterparty_order_id: str | None = None
    reason: str | None = None
    remaining: int | None = None


@dataclass(frozen=True, slots=True)
class RestingOrder:
    order_id: str
    owner: str
    side: Side
    price: int
    remaining: int
    priority: int


@dataclass(frozen=True, slots=True)
class Account:
    owner: str
    position: int = 0
    cash: int = 0


@dataclass(frozen=True, slots=True)
class BookSnapshot:
    bids: tuple[RestingOrder, ...]
    asks: tuple[RestingOrder, ...]
    accounts: tuple[Account, ...]
    accepted_order_ids: tuple[str, ...]


class InvariantViolation(RuntimeError):
    """The exchange state and its transcript disagree."""


def valid_tick(tick: object) -> bool:
    return type(tick) is int and 0 <= tick <= MAX_TICK


def _valid_identifier(value: object) -> bool:
    return type(value) is str and _IDENTIFIER.fullmatch(value) is not None


def _invalid_reason(intent: Intent) -> str | None:
    if not _valid_identifier(intent.owner):
        return "invalid_owner"
    if not _valid_identifier(intent.order_id):
        return "invalid_order_id"
    if isinstance(intent, OrderIntent):
        if not isinstance(intent.side, Side):
            return "invalid_side"
        if type(intent.price) is not int or not 1 <= intent.price <= MAX_PRICE:
            return "invalid_price"
        if type(intent.quantity) is not int or not 1 <= intent.quantity <= MAX_QUANTITY:
            return "invalid_quantity"
    return None


def normalize_intent(payload: object, *, tick: int, owner: str) -> Intent:
    """Validate a data-only worker result with runner-assigned owner and tick."""
    if type(payload) is not dict or not valid_tick(tick):
        raise ValueError("intent must be an object with a valid assigned tick")

    kind = payload.get("kind")
    if kind == "cancel" and payload.keys() == {"kind", "order_id"}:
        intent: Intent = CancelIntent(tick, owner, payload["order_id"])
    elif kind == "submit" and payload.keys() == {"kind", "order_id", "side", "price", "quantity"}:
        if type(payload["side"]) is not str:
            raise ValueError("invalid_side")
        try:
            side = Side(payload["side"])
        except ValueError:
            raise ValueError("invalid_side") from None
        intent = OrderIntent(tick, owner, payload["order_id"], side, payload["price"], payload["quantity"])
    else:
        raise ValueError("invalid intent kind or fields")

    reason = _invalid_reason(intent)
    if reason is not None:
        raise ValueError(reason)
    return intent


class OrderBook:
    """Single-instrument exchange with zero-sum cash and position accounting."""

    def __init__(self) -> None:
        self._orders: dict[str, RestingOrder] = {}
        self._levels: dict[Side, dict[int, dict[str, None]]] = {side: {} for side in Side}
        self._prices: dict[Side, list[int]] = {side: [] for side in Side}
        self._accepted: set[str] = set()
        self._accounts: dict[str, Account] = {}
        self._events: list[Event] = []
        self._last_tick = 0

    @property
    def events(self) -> tuple[Event, ...]:
        return tuple(self._events)

    def apply(self, intent: Intent) -> None:
        if not isinstance(intent, (OrderIntent, CancelIntent)):
            raise TypeError("expected an order or cancel intent")
        if not valid_tick(intent.tick) or intent.tick < self._last_tick:
            raise ValueError("intent tick must be valid and monotonic")
        self._last_tick = intent.tick

        reason = _invalid_reason(intent)
        if reason is not None:
            self._reject(intent, reason)
        elif isinstance(intent, CancelIntent):
            self._cancel(intent)
        else:
            self._submit(intent)
            self._check_uncrossed()

    def _record(self, kind: EventKind, intent: Intent, **fields: object) -> Event:
        event = Event(
            sequence=len(self._events) + 1,
            tick=intent.tick,
            kind=kind,
            owner=intent.owner if _valid_identifier(intent.owner) else "",
            order_id=intent.order_id if _valid_identifier(intent.order_id) else "",
            **fields,
        )
        self._events.append(event)
        return event

    def _reject(self, intent: Intent, reason: str) -> None:
        self._record(EventKind.REJECTED, intent, reason=reason)

    def _submit(self, intent: OrderIntent) -> None:
        if intent.order_id in self._accepted:
            self._reject(intent, "duplicate_order_id")
            return

        self._accepted.add(intent.order_id)
        self._accounts.setdefault(intent.owner, Account(intent.owner))
        accepted = self._record(
            EventKind.ACCEPTED, intent, side=intent.side, price=intent.price,
            quantity=intent.quantity, remaining=intent.quantity,
        )
        remaining = intent.quantity
        while remaining:
            resting = self._best_order(intent.side.opposite)
            if resting is None or not self._can_cross(intent, resting):
                break
            fill_quantity = min(remaining, resting.remaining)
            remaining -= fill_quantity
            self._execute_trade(intent, resting, fill_quantity, remaining)

        if remaining:
            self._rest(RestingOrder(intent.order_id, intent.owner, intent.side, intent.price, remaining, accepted.sequence))

    @staticmethod
    def _can_cross(intent: OrderIntent, resting: RestingOrder) -> bool:
        if intent.side == Side.BUY:
            return intent.price >= resting.price
        return intent.price <= resting.price

    def _rest(self, order: RestingOrder) -> None:
        self._orders[order.order_id] = order
        levels = self._levels[order.side]
        if order.price not in levels:
            insort(self._prices[order.side], order.price)
            levels[order.price] = {}
        levels[order.price][order.order_id] = None

    def _best_order(self, side: Side) -> RestingOrder | None:
        prices = self._prices[side]
        if not prices:
            return None
        price = prices[-1] if side == Side.BUY else prices[0]
        order_id = next(iter(self._levels[side][price]))
        return self._orders[order_id]

    def _remove(self, order: RestingOrder) -> None:
        del self._orders[order.order_id]
        levels = self._levels[order.side]
        level = levels[order.price]
        del level[order.order_id]
        if not level:
            del levels[order.price]
            self._prices[order.side].remove(order.price)

    def _cancel(self, intent: CancelIntent) -> None:
        order = self._orders.get(intent.order_id)
        if order is None:
            self._reject(intent, "unknown_order")
            return
        if order.owner != intent.owner:
            self._reject(intent, "not_order_owner")
            return

        self._remove(order)
        self._record(
            EventKind.CANCELED, intent, side=order.side, price=order.price,
            quantity=order.remaining, remaining=0,
        )

    def _execute_trade(self, intent: OrderIntent, resting: RestingOrder, quantity: int, remaining: int) -> None:
        resting_remainder = resting.remaining - quantity
        if resting_remainder:
            self._orders[resting.order_id] = replace(resting, remaining=resting_remainder)
        else:
            self._remove(resting)

        aggressor_delta = quantity if intent.side == Side.BUY else -quantity
        for owner, delta in ((intent.owner, aggressor_delta), (resting.owner, -aggressor_delta)):
            account = self._accounts[owner]
            self._accounts[owner] = Account(owner, account.position + delta, account.cash - resting.price * delta)
        self._record(
            EventKind.FILL, intent, side=intent.side, price=resting.price, quantity=quantity,
            counterparty=resting.owner, counterparty_order_id=resting.order_id, remaining=remaining,
        )

    def snapshot(self) -> BookSnapshot:
        return BookSnapshot(
            bids=self._side_snapshot(Side.BUY),
            asks=self._side_snapshot(Side.SELL),
            accounts=tuple(self._accounts[owner] for owner in sorted(self._accounts)),
            accepted_order_ids=tuple(sorted(self._accepted)),
        )

    def _side_snapshot(self, side: Side) -> tuple[RestingOrder, ...]:
        prices = self._prices[side]
        ordered_prices = reversed(prices) if side == Side.BUY else iter(prices)
        return tuple(
            self._orders[order_id]
            for price in ordered_prices
            for order_id in self._levels[side][price]
        )

    def check_invariants(self) -> None:
        snapshot = self.snapshot()
        active = snapshot.bids + snapshot.asks
        if len(active) != len(self._orders) or {order.order_id for order in active} != self._orders.keys():
            raise InvariantViolation("active-order index disagrees with price levels")
        for orders, side in ((snapshot.bids, Side.BUY), (snapshot.asks, Side.SELL)):
            queue_keys = [(-order.price if side == Side.BUY else order.price, order.priority) for order in orders]
            if any(order.side != side or order.remaining <= 0 for order in orders) or queue_keys != sorted(queue_keys):
                raise InvariantViolation("invalid active order or price-time priority")
        self._check_uncrossed()
        self._check_transcript()

    def _check_uncrossed(self) -> None:
        bids = self._prices[Side.BUY]
        asks = self._prices[Side.SELL]
        if bids and asks and bids[-1] >= asks[0]:
            raise InvariantViolation("crossed resting book")

    def _check_transcript(self) -> None:
        accepted: dict[str, Event] = {}
        remaining: dict[str, int] = {}
        positions: dict[str, int] = {}
        cash: dict[str, int] = {}
        last_tick = -1
        for sequence, event in enumerate(self._events, 1):
            if event.sequence != sequence or event.tick < last_tick:
                raise InvariantViolation("event sequence or simulated time regressed")
            last_tick = event.tick
            if event.kind == EventKind.ACCEPTED:
                if (
                    event.order_id in accepted or event.side is None or event.price is None
                    or event.quantity is None or event.quantity <= 0 or event.quantity != event.remaining
                ):
                    raise InvariantViolation("invalid accepted order or repeated order identifier")
                accepted[event.order_id] = event
                remaining[event.order_id] = event.quantity
                positions.setdefault(event.owner, 0)
                cash.setdefault(event.owner, 0)
            elif event.kind == EventKind.CANCELED:
                order = accepted.get(event.order_id)
                canceled = remaining.get(event.order_id, 0)
                if (
                    order is None or order.owner != event.owner or not canceled or event.quantity != canceled
                    or order.price != event.price or order.side != event.side or event.remaining != 0
                ):
                    raise InvariantViolation("cancellation does not match an open order")
                remaining[event.order_id] = 0
            elif event.kind == EventKind.FILL:
                self._verify_fill(event, accepted, remaining)
                delta = event.quantity if event.side == Side.BUY else -event.quantity
                positions[event.owner] += delta
                positions[event.counterparty] -= delta
                cash[event.owner] -= event.price * delta
                cash[event.counterparty] += event.price * delta

        expected_open = {order_id: quantity for order_id, quantity in remaining.items() if quantity}
        if expected_open != {order_id: order.remaining for order_id, order in self._orders.items()}:
            raise InvariantViolation("order quantity does not reconcile with the transcript")
        for order in self._orders.values():
            event = accepted[order.order_id]
            if (order.owner, order.side, order.price, order.priority) != (
                event.owner, event.side, event.price, event.sequence,
            ):
                raise InvariantViolation("active order attributes do not match the accepted order")
        if accepted.keys() != self._accepted or self._accounts != {
            owner: Account(owner, position, cash[owner]) for owner, position in positions.items()
        }:
            raise InvariantViolation("order identifiers or owner ledger do not reconcile")
        if sum(positions.values()) or sum(cash.values()):
            raise InvariantViolation("positions or cash do not conserve")

    @staticmethod
    def _verify_fill(event: Event, accepted: dict[str, Event], remaining: dict[str, int]) -> None:
        incoming = accepted.get(event.order_id)
        resting = accepted.get(event.counterparty_order_id)
        if (
            incoming is None or resting is None or incoming.side == resting.side
            or incoming.price is None or resting.price is None
        ):
            raise InvariantViolation("fill does not have two opposed accepted orders")
        crosses = incoming.price >= resting.price if incoming.side == Side.BUY else incoming.price <= resting.price
        quantity = event.quantity
        if (
            event.owner != incoming.owner or event.counterparty != resting.owner
            or event.side != incoming.side or event.price != resting.price
            or resting.sequence >= incoming.sequence or event.tick != incoming.tick
            or not crosses or quantity is None or quantity <= 0
            or quantity > min(remaining[incoming.order_id], remaining[resting.order_id])
        ):
            raise InvariantViolation("fill does not match the resting price, orders, or quantities")
        remaining[incoming.order_id] -= quantity
        remaining[resting.order_id] -= quantity
        if remaining[incoming.order_id] != event.remaining:
            raise InvariantViolation("fill remainder does not reconcile")
