"""Synthetic baseline agents and deterministic replay."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
import hashlib
import json
from random import Random
from typing import Protocol

from .book import (
    BookSnapshot,
    CancelIntent,
    Event,
    EventKind,
    Intent,
    OrderBook,
    OrderIntent,
    Side,
    valid_tick,
)


REPLAY_FORMAT_VERSION = 1
MAX_WORKLOAD_STEPS = 10_000


@dataclass(frozen=True, slots=True)
class MarketResult:
    events: tuple[Event, ...]
    snapshot: BookSnapshot
    workload_hash: str
    event_hash: str
    state_hash: str
    trade_count: int
    executed_lots: int


class TradingAgent(Protocol):
    """A trusted baseline strategy that supplies synthetic market intents."""

    owner: str

    def orders(self, tick: int, reference: int, random: Random) -> tuple[Intent, ...]: ...


class MarketMaker:
    """Post both sides near the reference and retire aging quotes."""

    owner = "maker"

    def orders(self, tick: int, reference: int, random: Random) -> tuple[Intent, ...]:
        size = random.randint(4, 8)
        bid = OrderIntent(tick, self.owner, f"maker-bid-{tick}", Side.BUY, reference - 1, size)
        ask = OrderIntent(tick, self.owner, f"maker-ask-{tick}", Side.SELL, reference + 1, size)
        return (bid, ask, CancelIntent(tick + 3, self.owner, bid.order_id), CancelIntent(tick + 3, self.owner, ask.order_id))


class LiquidityProvider:
    """Occasionally rest a smaller order deeper in the book."""

    owner = "liquidity"

    def orders(self, tick: int, reference: int, random: Random) -> tuple[Intent, ...]:
        if tick % 2:
            return ()
        side = random.choice(tuple(Side))
        price = reference - 3 if side == Side.BUY else reference + 3
        order = OrderIntent(tick, self.owner, f"liquidity-{tick}", side, price, random.randint(2, 4))
        return (order, CancelIntent(tick + 6, self.owner, order.order_id))


class FlowTrader:
    """Submit seeded demand that alternates between resting and crossing."""

    owner = "flow"

    def orders(self, tick: int, reference: int, random: Random) -> tuple[Intent, ...]:
        side = random.choice(tuple(Side))
        offset = random.randint(-2, 4)
        price = reference + offset if side == Side.BUY else reference - offset
        order = OrderIntent(tick, self.owner, f"flow-{tick}", side, price, random.randint(1, 8))
        return (order, CancelIntent(tick + 2, self.owner, order.order_id))


def generate_workload(seed: int, steps: int = 100) -> tuple[Intent, ...]:
    """Generate normal activity independently of the runtime order book."""
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    if type(steps) is not int or not 1 <= steps <= MAX_WORKLOAD_STEPS:
        raise ValueError(f"steps must be between 1 and {MAX_WORKLOAD_STEPS}")
    reference_random = Random(seed)
    agents: tuple[TradingAgent, ...] = (MarketMaker(), LiquidityProvider(), FlowTrader())
    agent_randoms = tuple(Random(reference_random.getrandbits(64)) for _ in agents)
    intents: list[Intent] = []
    reference = 100
    for tick in range(steps):
        reference = min(125, max(75, reference + reference_random.choice((-1, 0, 0, 1))))
        for agent, random in zip(agents, agent_randoms):
            intents.extend(agent.orders(tick, reference, random))
    return tuple(sorted(intents, key=lambda intent: intent.tick))


def _hash_record(record: object) -> str:
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def replay(intents: Iterable[Intent]) -> MarketResult:
    """Replay by simulated tick, preserving input order for equal ticks."""
    ordered = list(intents)
    for intent in ordered:
        if not isinstance(intent, (OrderIntent, CancelIntent)):
            raise TypeError("expected an order or cancel intent")
        if not valid_tick(intent.tick):
            raise ValueError("intent tick is invalid")
    ordered.sort(key=lambda intent: intent.tick)

    book = OrderBook()
    for intent in ordered:
        book.apply(intent)
    book.check_invariants()
    events = book.events
    snapshot = book.snapshot()
    trades = [event for event in events if event.kind == EventKind.FILL]
    return MarketResult(
        events=events,
        snapshot=snapshot,
        workload_hash=_hash_record([asdict(intent) for intent in ordered]),
        event_hash=_hash_record([asdict(event) for event in events]),
        state_hash=_hash_record(asdict(snapshot)),
        trade_count=len(trades),
        executed_lots=sum(trade.quantity for trade in trades),
    )
